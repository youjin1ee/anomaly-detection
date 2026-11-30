# 그림자 운영 (shadow run)

## 목적

- 확정 앙상블을 실제 쿠버네티스 환경에서 1~2주 돌리며 탐지 결과만 기록
- 경고는 어디로도 보내지 않음. 알림 매니저, 웹훅, 기존 경고 도구와 연결 없음
- 기록한 `anomaly_tier`를 기존 고정 임계 경고 기록과 나중에 비교

## 구성

- 네임스페이스 하나(`anomaly-shadow`)에만 리소스 생성. 다른 네임스페이스는 읽기 전용
- 사이드카 Deployment 1개(replicas 1)
  - 기존 메트릭 저장소의 쿼리 엔드포인트만 읽음. 기존 저장소와 수집기 설정은 건드리지 않음
  - 기본 앙상블(awsrcf-nab, subpca, fixed, seasonal). 백필 7일
  - 요청 CPU 0.5, 메모리 요청 768Mi, 한도 1536Mi. GPU 사용 없음
- VictoriaMetrics single 1개(PVC 5Gi, 보존 30일)
  - 사이드카의 `/metrics`를 60초마다 긁어 저장
  - 요청 CPU 0.1, 메모리 요청 256Mi, 한도 512Mi
- 매니페스트: [`examples/kubernetes/shadow/shadow.yaml`](../examples/kubernetes/shadow/shadow.yaml)
- 탐지 쿼리 원문은 레포에 두지 않음. 예시 쿼리 3개만 들어 있고, 실제 목록은 적용 시 ConfigMap `anomaly-detection-config`를 교체

## 배포

- 이미지: 노드 아키텍처에 맞춰 빌드해 노드가 받을 수 있는 레지스트리에 올림
  - `docker buildx build --platform linux/amd64 -t <registry>/anomaly-detection:<tag> --push .`
- `shadow.yaml`의 자리표시자(`<registry>`, `<tag>`, `<vmselect-service>`, `<metrics-namespace>`, `<storage-class>`)를 채움
- ConfigMap `anomaly-detection-config`의 탐지기 목록을 실제 쿼리로 교체
  - 적용 전 `anomaly-detection validate --config <파일>`로 검사
  - 실제 설정 파일은 레포 밖에 보관
- `kubectl apply -f`로 적용

## 확인 항목

- 파드 Ready. 백필 중에는 startupProbe가 `/readyz`를 기다림(최대 20분)
- 사이드카 `/metrics`
  - `anomaly_score`, `anomaly_tier`
  - `anomaly_component_active`가 `awsrcf-nab` 포함 4개에서 1. `seasonal`은 일 주기가 약한 계열에서 0일 수 있음
  - `anomaly_detector_query_failures_total`이 늘지 않음
- VictoriaMetrics single: 같은 `anomaly_score`가 조회되고 PVC에 쌓임
- 점수 시작 시각: 백필이 끝나 `anomaly_detector_ready`가 1이 되는 시각. 계열 단위로 5일치 이력이 있어야 점수가 나옴
- 부하: 사이드카 CPU와 메모리, 조회 대상 저장소에 주는 쿼리 수(탐지기 수 곱하기 분당 1회)와 주기를 첫 1시간 기록. 부하가 크면 `defaults.interval`을 늘림

## 철수

- `kubectl delete namespace anomaly-shadow`
- 스토리지 클래스의 회수 정책이 Retain이면 PV가 남음. PV를 따로 확인해 삭제
- 다른 네임스페이스에 만든 것이 없으므로 그 밖의 정리는 없음

## 한계

- 상태를 디스크에 저장하지 않음. 재시작하면 백필을 다시 함
- 비교는 1~2주 기록이 쌓인 뒤 별도 작업
