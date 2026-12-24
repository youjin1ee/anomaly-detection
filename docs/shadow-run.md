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
- 점수 전용 Prometheus 1개(PVC 5Gi, 보관 기간 30일)
  - `anomaly-detection:8080/metrics`에서 60초마다 점수와 학습 상태를 수집
  - 요청 CPU 0.1, 메모리 요청 256Mi, 한도 512Mi
- 매니페스트: [`examples/kubernetes/shadow/shadow.yaml`](../examples/kubernetes/shadow/shadow.yaml)
- 탐지 쿼리 원문은 레포에 두지 않음. 예시 쿼리 3개만 들어 있고, 실제 목록은 적용 시 ConfigMap `anomaly-detection-config`를 교체

## 기존 설치에서 전환

원본 메트릭은 기존 저장소에서 계속 읽는다. 점수는 `prometheus-data`라는 새 PVC에 쌓인다.
`vm-data`는 기존 저장소에 그대로 둔다. 과거 점수를 조회할 때는 해당 저장소를 사용한다.
새 점수와 원본 시각을 확인한 뒤 조회 주소를 `http://prometheus-scores:9090`으로 바꾼다.
배포 후에도 이전 수집기는 계속 돌아간다. 모든 조회처가 새 주소로 전환됐는지 확인한 뒤 이전 수집기를 중지한다.

## 배포

실제 배포 순서. 주소, 계정, 비밀은 환경별 값으로 바꿔 씀

- 이미지는 공개 이미지 `ghcr.io/youjin1ee/anomaly-detection-sidecar:0.1.0`(amd64, arm64)를 씀. 클러스터가 ghcr.io에서 받지 못할 때만 아래 두 항목으로 비공개 레지스트리에 올리고 `shadow.yaml`의 `image`를 바꿈
- 이미지 레지스트리
  - 비공개 프로젝트(`anomaly-shadow`)를 새로 만들고 그 프로젝트에만 push와 pull 권한이 있는 로봇 계정을 만듦(만료 30일)
  - 관리자 권한은 이 두 가지에만 한 번 사용. 이후 push와 클러스터 pull은 로봇 계정만 사용
  - 레지스트리 인증서가 사설 CA면 CA 인증서(공개 값)로 검증하고 검증을 끄지 않음
- 이미지 올리기
  - 노드 아키텍처에 맞춰 빌드(`docker buildx build --platform linux/amd64 -t <registry>/anomaly-detection-sidecar:<tag> --output type=docker,dest=<tar> .`). 이미지는 tar 파일로 내보냄
  - 빌드한 머신이 레지스트리 이름을 못 풀거나 sudo가 없으면 skopeo 컨테이너로 올림. `--add-host <registry-host>:<ip>`, CA 디렉터리와 위 `<tar>`를 읽기 전용으로 마운트
  - 로봇 토큰은 stdin으로만 넘김(`skopeo login --password-stdin`). 명령줄과 파일에 남기지 않음
  - `skopeo copy docker-archive:<tar> docker://<registry>/anomaly-detection-sidecar:<tag>` 뒤 `skopeo inspect`로 아키텍처 확인
- `shadow.yaml`의 자리표시자(`<prometheus-service>`, `<metrics-namespace>`, `<storage-class>`)를 채움
  - 비공개 프로젝트면 사이드카 파드 스펙에 `imagePullSecrets`를 추가
  - 스토리지 클래스는 PV 회수 정책을 보고 고름. Retain이면 철수 때 PV를 따로 지워야 함
- 네임스페이스와 pull secret
  - `kubectl create namespace anomaly-shadow`
  - 토큰은 명령줄 인자로 넘기지 않음. `umask 077`로 권한 600 임시 파일 `<cfg>`에 docker config JSON을 만듦(토큰은 파일에서 `jq --rawfile`로 읽음)
    - `jq -n --rawfile t <토큰 파일> --arg s <registry> --arg u <robot> '{auths:{($s):{auth:("\($u):\($t|rtrimstr("\n"))"|@base64)}}}' > <cfg>`
  - `kubectl -n anomaly-shadow create secret generic <name> --from-file=.dockerconfigjson=<cfg> --type=kubernetes.io/dockerconfigjson`
  - 만든 뒤 바로 `rm <cfg>`
- ConfigMap `anomaly-detection-config`의 탐지기 목록을 실제 쿼리로 교체
  - 적용 전 `anomaly-detection validate --config <파일>`로 검사
  - 탐지기마다 `model.params.metric_kind`(request, latency, error, resource, other)를 꼭 지정. 비우면 `other`로 돌아 지연과 오류의 상승 전용 규칙, 희소 지표 제외, 요청량 0 급락 규칙이 꺼짐. 0 급락 규칙은 `request`에 `zero_is_real: true`도 필요
  - 실제 설정 파일과 적용한 매니페스트 사본은 레포 밖에 두고 적용 후 지움
- `kubectl apply -f`로 적용. 매니페스트 안에서 ConfigMap을 바꿀 때는 `kind: ConfigMap`인 문서만 치환(Deployment의 `configMap` 참조까지 바꾸지 않게 주의)

## 확인 항목

- 파드 Ready. 백필 중에는 startupProbe가 `/readyz`를 기다림(최대 20분)
- 사이드카 `/metrics`
  - `anomaly_score`, `anomaly_tier`
  - `anomaly_component_active`가 `awsrcf-nab` 포함 4개에서 1. `seasonal`은 일 주기가 약한 계열에서 0일 수 있음
  - `anomaly_detector_query_failures_total`이 늘지 않음
- `kubectl -n anomaly-shadow port-forward service/prometheus-scores 9090:9090`으로 접속해 Prometheus에서 다음 표현식을 확인
  - `up{job="anomaly-detection"}`이 1이면 수집 성공
  - `anomaly_detector_training_samples_remaining > 0`으로 계열별로 학습에 더 필요한 표본 수 확인
  - `anomaly_detector_ready == 1`인 계열의 `anomaly_score`와 `anomaly_sample_timestamp_seconds`를 감지기 출력과 비교
  - 점수가 없으면 원본 시각, 남은 학습 표본 수와 조회 실패 여부를 확인. 학습 직후에는 다음 표본이 들어와야 점수가 생김
- 점수 시작 시각: 백필이 끝나 `anomaly_detector_ready`가 1이 되는 시각. 계열 단위로 5일치 이력이 있어야 점수가 나옴
- 부하: 사이드카 CPU와 메모리, 조회 대상 저장소에 주는 쿼리 수(탐지기 수 곱하기 분당 1회)와 주기를 첫 1시간 기록. 부하가 크면 `defaults.interval`을 늘림

## 철수

- `kubectl delete namespace anomaly-shadow`(Deployment, Service, ConfigMap, pull secret, PVC 포함)
- 레지스트리에서 로봇 계정과 `anomaly-shadow` 프로젝트(이미지 포함) 삭제. 로봇 토큰 파일도 지움
- 스토리지 클래스의 회수 정책이 Retain이면 PV가 남음. PV를 따로 확인해 삭제
- 다른 네임스페이스에 만든 것이 없으므로 그 밖의 정리는 없음

## 첫 배포 실측 (2026-11-30, VictoriaMetrics를 쓰던 테스트 클러스터)

- 탐지기 34개, 계열 85개. 파드 시작에서 Ready까지 약 6분(7일 백필 포함). 첫 점수는 Ready 직후 저장됨
- 구성 요소: `awsrcf-nab`, `subpca`, `fixed`는 전 계열에서 1. `seasonal`은 85개 계열에서 모두 0(일 주기 약함)
- amd64 노드에서 `awsrcf-nab`의 JVM 자식 프로세스가 정상 동작. 쿼리 실패 0
- 부하(Ready 후 30분)
  - 사이드카 CPU 약 0.005코어(백필 중에는 한도까지 사용), 메모리 작업 집합 약 610MiB(한도 1536Mi)
  - VictoriaMetrics single CPU 약 0.002코어, 메모리 약 120MiB
  - 조회 대상 저장소에는 즉시 쿼리 분당 34회. 백필 때만 범위 쿼리 34회
- Ready 후 30분 동안 `anomaly_tier`가 1 이상인 계열이 여럿 나옴. 경고는 보내지 않으며 기존 경고 기록과 비교는 기록이 쌓인 뒤 함
- 스토리지 클래스는 회수 정책이 Retain인 로컬 경로 클래스를 씀. 철수 후 PV가 남으므로 따로 삭제

## 한계

- 상태를 디스크에 저장하지 않음. 재시작하면 백필을 다시 함
- 비교는 1~2주 기록이 쌓인 뒤 별도 작업
