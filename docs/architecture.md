# 아키텍처

콘솔에서 만든 AWS 리소스를 찾아서, 그 리소스를 Terraform 코드로 옮긴 PR을 만든다. 리소스 종류는 가리지 않는다. 봇은 두 부분으로 나뉜다.

| 부분 | 어디서 도나 | 하는 일 |
|---|---|---|
| A 감지기 | 감시할 AWS 계정의 Lambda | 콘솔 변경을 사람별로 모아 GitHub로 보낸다 |
| B 코드 생성기 | 인프라 레포의 GitHub Actions | 가져올 리소스를 정하고 Terraform 코드를 만든 뒤, plan으로 검증하고 PR과 Slack 알림을 보낸다 |

A와 B는 변경 이벤트 JSON 하나로만 이어진다. 형식은 [`contract/change-event.schema.json`](../contract/change-event.schema.json)에 있다.

## 전체 흐름

```
[AWS 계정]
  콘솔 사용자의 API 호출
    → CloudTrail
    → EventBridge 규칙: 콘솔 세션의 쓰기 호출만 고른다
                        us-east-1에만 오는 글로벌 서비스 이벤트는 메인 리전 버스로 전달한다
    → collector Lambda: HANDLERS에 있는 이벤트 → 리소스(타입, import ID)로 바꾼다
                        그 밖의 생성 이벤트 → 다듬은 원본 이벤트로 둔다
                        이름이 prefix에 맞지 않으면 버린다. 이름이 없으면 pending
    → DynamoDB: 계정#범위#사람 단위로 묶어 둔다
    → flusher Lambda (1분마다): 1분 동안 새 이벤트가 없는 묶음을 꺼낸다
                                pending 이벤트는 prefix 리소스를 가리킬 때만 남긴다
                                이미 코드로 관리 중인 리소스를 표시한다
    → GitHub repository_dispatch

[인프라 레포 GitHub Actions]
    → codify.py: 원본 이벤트는 Claude가 타입·import ID를 추론하고, 코드가 검증하고, import로 확인한다
                 import 블록 + plan -generate-config-out으로 원본 코드를 만든다
                 Claude가 정리하고, lint와 plan으로 검증한다 (최대 3회)
    → publish.py: 브랜치를 푸시하고 PR을 연 뒤 Slack으로 알린다
                  옮기지 못한 변경은 "직접 옮겨야 함"으로 알린다
```

봇은 plan까지만 한다. 머지한 뒤 apply는 팀의 apply 파이프라인(없으면 사람)이 한다.

## A. 감지기

### 이벤트 받기

- EventBridge 규칙이 `sessionCredentialFromConsole = "true"`인 CloudTrail 이벤트를 collector로 보낸다. EventBridge에는 원래 쓰기 호출만 들어온다.
- IAM·Route 53·CloudFront 같은 글로벌 서비스 이벤트는 us-east-1에만 온다. us-east-1에 같은 규칙을 두고 메인 리전 기본 버스로 전달한다.
- 관련 Terraform: `terraform/eventbridge/rule.tf`, `forward.tf`

### 이벤트 고르기 (`collector.py`, `mapping.py`)

1. 콘솔 호출인지, 제외한 사람(`EXCLUDED_PRINCIPALS`)인지, 허용 범위(`ALLOWED_SCOPES`)인지 다시 확인한다.
2. 이벤트에 따라 두 갈래로 나뉜다.

| | `HANDLERS`에 있는 이벤트 | 그 밖의 이벤트 |
|---|---|---|
| 대상 | 보안 그룹·규칙, S3 버킷·설정 4종, IAM 역할·정책·정책 연결·인라인 정책 (12종) | 이름이 생성 동사로 시작하는 이벤트: `Create`, `Run`, `Put`, `Allocate`, `Authorize`, `Attach`, `Associate`, `Add`, `Register`, `Request`, `Import`, `Copy` |
| 하는 일 | 리소스 `(Terraform 타입, import ID, ARN, 이름 힌트)`로 바꾼다 | 원본 이벤트를 다듬어 둔다. 타입과 ID는 B가 정한다 |
| 이름 | 리소스 이름. 이름이 없는 하위 리소스는 부모 이름 (보안 그룹 규칙은 EC2에서 그룹 이름 조회) | 요청의 자기 이름 키와 `Name` 태그 |
| 저장 | 묶음의 `resources` | 묶음의 `events` |

- 그 밖의 이벤트는 `watch_unknown_events = false`면 버린다. `signin`·`sts` 서비스와 `ignored_events`에 적은 이벤트도 버린다.
- **자기 이름:** `name` 키, 또는 `<리소스>Name`·`<리소스>Identifier` 키 중 `<리소스>`가 이벤트 이름에 들어 있는 것만 본다.
  `CreateLogGroup`의 `logGroupName`은 자기 이름이고, `CreateTrail`의 `s3BucketName`은 다른 리소스를 가리키는 값이다.
  `Name` 태그는 `tagSpecificationSet`, `tags`, `tagsList`, `Tags` 형식을 모두 본다. `alias/clickops-key`처럼 경로가 붙은 이름은 마지막 조각도 본다.
- **prefix:** 이름이 `WATCH_NAME_PREFIXES`로 시작하지 않으면 `filtered` 로그를 남기고 버린다.
  자기 이름이 없는 이벤트(`CreateRoute`, `PutTargets` 등)는 `pending`으로 두고 flusher가 정한다. prefix 목록이 비어 있으면 전부 남긴다.
- **다듬기:** `eventID`, `eventTime`, `eventSource`, `eventName`, `awsRegion`, `requestParameters`, `responseElements`만 남긴다.
  요청 ID·클라이언트 토큰은 빼고, 512자가 넘는 문자열은 자른다. 실제 이벤트는 다듬으면 0.3~1.6KB다. 16KB가 넘으면 ID만 둔다.

범위는 리전 이름이다. 글로벌 서비스(`GLOBAL_SERVICES`)만 `global`이다. Terraform 루트를 나누는 단위로 쓴다.

### 묶기 (DynamoDB `console-to-code-groups`)

| 속성 | 내용 |
|---|---|
| `group_key` | `계정#범위#사람`. 사람은 IAM 사용자 이름, SSO면 세션 이름(보통 이메일) |
| `resources` | `HANDLERS` 리소스 JSON의 문자열 집합. 같은 리소스가 여러 번 와도 한 번만 남는다 |
| `events` | `{"pending": …, "event": 다듬은 이벤트}`의 문자열 집합. 50개를 넘으면 그 뒤로는 ID만 둔다 (항목 400KB 한도) |
| `event_ids` | CloudTrail 이벤트 ID 집합 |
| `first_seen`, `last_seen` | 처음과 마지막 이벤트 시각 |
| `user_identity`, `account_id`, `scope_name` | 보낼 때 쓰는 값 |
| `expires_at` | TTL 7일. 보내지 못한 묶음도 결국 지워진다 |
| `attempts`, `retry_at` | 보내다 실패한 묶음만 있다. 실패 횟수와 다시 꺼낼 시각 |

### 보내기 (`flusher.py`, `state_index.py`)

1. 1분마다 돈다. `last_seen`이 1분(`QUIET_SECONDS`) 넘게 지났고 `retry_at`이 지난 묶음을 조건부 삭제로 꺼낸다.
   그사이 새 이벤트가 들어왔으면 꺼내지 않고 다음 주기로 미룬다.
   남은 실행 시간이 40초보다 적으면 새 묶음을 꺼내지 않는다. 꺼낸 뒤 시간 초과로 죽으면 묶음을 잃기 때문이다.
2. state 버킷의 모든 `.tfstate`로 두 가지 색인을 만든다.
   - `(타입, ID 또는 ARN)` 색인: `HANDLERS` 리소스가 이미 관리 중이면 `managed: true`를 붙인다.
   - 이름 색인: 이름(`name`, `bucket`, `*_name`)이나 `Name` 태그가 prefix로 시작하는 리소스의 ID·ARN·이름.

   state는 필요할 때만 읽는다. `HANDLERS` 리소스가 있는 묶음이거나, 같은 묶음 안에서 부모를 찾지 못한 `pending` 이벤트가 남은 묶음일 때다.
   읽을 때마다 버킷 목록은 새로 받지만, ETag·수정 시각·크기가 그대로인 파일은 다시 받지 않고 이전 색인을 쓴다.
   한 번 만든 색인은 60초 동안 다시 만들지 않는다.
3. `pending` 이벤트는 아래 중 하나면 남기고, 아니면 버리고 `filtered` 로그를 남긴다. 남는 이벤트가 생기면 다시 본다.
   - 요청이 가리키는 값이 같은 묶음에서 남은 이벤트·리소스가 만든 값이다. 예: `CreateRouteTable` 다음의 `CreateRoute`
   - 요청이 가리키는 값이 이름 색인에 있다. 예: 코드에 있는 라우팅 테이블 `clickops-vpc-public`에 경로 추가
   - 이 이벤트가 만든 값을 남은 이벤트가 가리킨다. 예: 이름 없는 KMS 키와 그 키에 붙인 `alias/clickops-key`
   - "만든 값"은 응답의 ID·ARN 중 요청에 없던 것이다. 응답에 다시 나온 부모 VPC ID나 계정 ID로는 잇지 않는다.
4. 보낼 리소스·이벤트가 없으면(이미 관리 중인 리소스뿐) 보내지 않는다.
5. 원본은 시간순으로 20개, 32KB까지만 싣고 나머지는 ID만 보낸다(`truncated`).
   GitHub `repository_dispatch` 페이로드는 65,535자 이하여야 해서, 보내는 본문(UTF-8)이 60KB가 넘으면 큰 이벤트부터 ID만 남긴다.
   크기는 실제로 보내는 바이트로 잰다.
6. 사람을 `identity_map`으로 GitHub·Slack ID에 연결하고 인프라 레포에 `repository_dispatch`(`console-change`)를 보낸다.

### 실패했을 때

묶음을 꺼낸 뒤 어디서 실패하든(tfstate 읽기, 변환, 보내기) 묶음을 잃지 않는다.

| 경우 | 하는 일 | 로그 |
|---|---|---|
| 처음 실패하거나 다시 실패 | 묶음을 되돌리고 1·2·4·…분(최대 1시간) 뒤에 다시 꺼낸다. 401·403이면 토큰을 다시 읽는다 | `flush_failed` (WARNING, `retry_at`) |
| 10번째 실패, 또는 다시 보내도 소용없는 실패 (HTTP 400·413·422, 이벤트를 모두 ID만 남겨도 한도 초과) | 포기한다. 묶음은 지워진다 | `flush_failed` (ERROR, `gave_up`, `change`) |
| 묶음을 되돌리는 것마저 실패 | 실행을 실패로 끝낸다 | `flush_failed` (ERROR, `lost`, `change`) |

`change`는 변경 이벤트 JSON 그대로다. 인프라 레포 워크플로를 수동 실행할 때 `change_json`에 넣으면 다시 돌릴 수 있다.
크기 때문에 포기한 변경은 워크플로 입력 한도(65,535자)를 넘으므로, `resources`·`events`·`cloudtrail_event_ids`를 여러 변경으로 나눠 넣는다.
나눈 변경은 `change_id` 끝의 해시를 서로 다르게 바꾼다(브랜치 이름이 된다).
변경 이벤트를 만들기 전에 실패했으면 대신 계정·범위·리소스·CloudTrail 이벤트 ID를 남긴다.

collector가 비동기 재시도(2회)까지 실패한 이벤트는 SQS 큐 `console-to-code-collector-failures`에 14일 동안 남는다.
보안 그룹 규칙의 부모 그룹 이름을 EC2에서 읽지 못한 경우도 여기로 온다(예전에는 prefix에 안 맞는 것으로 보고 버렸다).

아래 경우에 알람이 SNS 토픽 `console-to-code-alerts`로 간다. `alert_email`을 정하면 메일로 받는다.

| 알람 | 언제 |
|---|---|
| `console-to-code-flush-failed` | flusher 로그에 `flush_failed`가 남음 (재시도 예정 포함). 토큰 만료·레포 권한·GitHub 장애 |
| `console-to-code-flusher-errors` | flusher 실행 자체가 실패함 |
| `console-to-code-collector-failures` | collector 실패 큐에 이벤트가 새로 들어옴 |

## 변경 이벤트 (v2)

| 필드 | 내용 |
|---|---|
| `schema_version` | 형식 버전 (지금 2). 바꾸면 올린다. B는 v1(`events` 없음)도 받는다 |
| `change_id` | `chg-<날짜>-<시각>-<해시>`. 브랜치·파일 이름에 쓴다 |
| `account`, `region` | 대상 계정과 범위(리전 또는 `global`) |
| `actor` | 바꾼 사람의 ARN, 이름, GitHub·Slack ID |
| `resources[]` | `HANDLERS` 리소스: `tf_type`, `import_id`, `arn`, `name_hint`, `managed` |
| `events[]` | 그 밖의 생성 이벤트(다듬은 것). ID만 있는 것은 `truncated: true` |
| `cloudtrail_event_ids` | 근거가 된 CloudTrail 이벤트 |

`resources`와 `events` 중 하나는 비어 있지 않다. 예시는 [`contract/example-change.json`](../contract/example-change.json)이다. 워크플로를 수동 실행할 때도 이 형식을 쓴다.

## B. 코드 생성기

### 워크플로 (`workflows/console-to-code.yml`)

1. GitHub App 토큰을 발급받고 레포를 체크아웃한다.
2. 변경 이벤트를 파일로 저장한다. 페이로드는 셸에 직접 넣지 않고 환경 변수로만 넘긴다.
3. OIDC로 대상 계정의 `console-to-code-readonly` 역할을 받는다.
4. `codify.py`를 실행한다.
5. 결과와 상관없이 `publish.py`를 실행한다.

### 타입·import ID 찾기 (`codify.py`의 `resolve_events`, `resolve.py`)

`events`가 있을 때만 돈다. 레포 밖 임시 루트에서 한다.

1. `truncated` 이벤트는 Event history(`LookupEvents`)에서 원본을 찾아 다듬는다. 못 찾으면 "직접 옮겨야 함"으로 넘긴다.
2. `terraform providers schema -json`으로 aws provider의 리소스 타입 목록을 얻는다. 레포의 lock 파일을 써서 버전을 맞춘다.
3. Claude에 이벤트와 이미 찾은 리소스를 주고 묻는다(`cleanup.infer`). 답 형식은 `{"resources": [{event_id, tf_type, import_id, name_hint}], "skipped": [{event_id, reason}]}`이다.
4. 코드가 검증한다. 문제가 있으면 문제 목록을 주고 다시 묻는다 (최대 2회).

   | 검사 | 막는 것 |
   |---|---|
   | 타입이 provider 스키마에 있다. 없으면 비슷한 타입을 알려 준다 | 지어낸 타입 |
   | import ID를 이루는 값이 모두 그 이벤트 안에 있다. `/` `:` `,` `\|` `_`로 나눈 3자 이상 조각 기준이고, ARN은 통째로 본다 | 프롬프트 주입으로 이 변경과 상관없는 기존 리소스를 끌어오는 것 |
   | ARN이면 계정이 변경의 계정이다 | 다른 계정의 리소스 |
   | 막는 타입이 아니다 (`aws_secretsmanager_secret_version`, `aws_ssm_parameter`, `aws_iam_access_key` 등) | 비밀 값이나 그 흔적이 PR에 들어가는 것. 이 타입은 "직접 옮겨야 함"으로 넘긴다 |
   | 모든 이벤트가 `resources`나 `skipped`에 있다 | 빠뜨린 이벤트 |
   | 한 묶음에 30개 이하다 | 폭주 |

5. 같은 타입·ID가 이미 state에 있으면 뺀다.
6. import 블록을 쓰고 `plan -generate-config-out`으로 시험한다. 코드가 나오지 않은 리소스가 import에 실패한 것이다.
   실패하면 Terraform 오류를 주고 한 번 더 묻고, 그래도 실패하면 "직접 옮겨야 함"으로 넘긴다.
7. 통과한 리소스를 `HANDLERS` 리소스와 합쳐 다음 단계로 넘긴다. 하나도 없으면 결과는 `manual`이다.

### 코드 만들기 (`codify.py`)

- `managed`가 아닌 리소스만 다룬다. 없으면 `skipped`로 끝난다.
- 레포에 `.console-to-code.toml`이 있으면 모듈 모드로 기존 루트에 넣는다. 안 되면 `imported/` 방식으로 만든다.
  모듈 모드는 [모듈 모드](module-mode.md)에 있다. `module_dirs` 규칙에 없는 타입은 `imported/`로 간다.
- `imported/` 방식:
  1. `imported/<계정>/<범위>/` 루트를 만든다. 처음이면 backend와 provider도 쓴다.
  2. import 블록을 쓰고 `terraform plan -generate-config-out`으로 원본 코드를 얻는다.
  3. Claude가 원본 코드를 정리한다(`cleanup.py`). 계산 속성 제거, 같은 루트의 리소스 참조로 바꾸기, 별도 리소스와 겹치는 인자 빼기 등.
  4. `verify.py`의 lint와 plan 검사를 돌린다. 문제가 있으면 문제 목록을 Claude에 넘겨 다시 시도한다.
  5. 가장 문제가 적은 후보를 import 블록과 한 파일로 합친다.
- **통과 조건:** plan이 import만 있고 변경이 0이며, lint도 통과해야 한다.

| 파일 | 역할 |
|---|---|
| `codify.py` | 전체 순서, terraform 실행, 추론 단계, state에서 ID 찾기 |
| `resolve.py` | 추론 답 검증, import 오류 읽기, 이벤트 다듬기 |
| `cleanup.py` | Claude 호출과 프롬프트 (추론, 정리) |
| `verify.py` | lint, plan 검사, 파일 변경 검사 |
| `config.py` | `.console-to-code.toml` 읽기, 루트 고르기 |
| `placement.py` | 모듈 모드에서 폴더·변수·출력·`module` 블록 정하고 쓰기 |
| `hclutil.py` | HCL 파싱, 이름 짓기, import 블록 |

### 알리기 (`publish.py`)

| 상태 | 결과 |
|---|---|
| `ok` | 일반 PR + 바꾼 사람에게 DM + 기록 채널 |
| `needs_human` | draft PR + DM + 기록 채널 |
| `manual` | PR 없이 "직접 옮겨야 함" DM + 기록 채널 |
| `skipped` | 아무것도 안 함 |
| `failed` | 기록 채널에만 남기고 워크플로 실패 |

- PR 리뷰어는 바꾼 사람의 GitHub ID다. 모르면 `CONSOLE_TO_CODE_REVIEWERS`로 간다.
- PR 설명의 리소스 표에는 Claude가 추론한 리소스를 표시한다. 옮기지 못한 변경은 "직접 옮겨야 하는 변경"에 적는다.
- PR 설명에는 변경 이벤트 JSON이 들어간다. 충돌이 나면 이 JSON으로 워크플로를 다시 돌린다.

## 자격 증명과 권한

| 누가 | 무엇으로 | 할 수 있는 것 |
|---|---|---|
| collector | Lambda 실행 역할 `console-to-code-collector` | 묶음 테이블에 쓰기(`UpdateItem`), `ec2:DescribeSecurityGroups`, 실패 큐에 쓰기 |
| flusher | Lambda 실행 역할 `console-to-code-lambda` | 묶음 테이블 읽기·꺼내기·되돌리기, 토큰 시크릿 읽기, state 버킷 읽기 |
| flusher | fine-grained 토큰 (Secrets Manager) | 인프라 레포에 `repository_dispatch` |
| 워크플로 | GitHub App 토큰 | 브랜치 푸시, PR 생성. 기본 토큰과 달리 이 PR에서는 다른 워크플로도 돈다 |
| 워크플로 | OIDC → `console-to-code-readonly` (`ReadOnlyAccess`) | `terraform init`·`plan`, state 읽기, Event history 조회. 인프라 레포 기본 브랜치에서만 쓸 수 있다 |
| `cleanup.py` | `ANTHROPIC_API_KEY` | Claude API 호출. 없으면 `HANDLERS` 밖의 리소스는 전부 "직접 옮겨야 함"이 된다 |
| `publish.py` | `SLACK_BOT_TOKEN` | DM, 기록 채널 |

두 Lambda 역할이 쓸 수 있는 것은 봇 자신의 묶음 테이블과 실패 큐뿐이다. 인프라 리소스에 쓰기 권한이 있는 자격 증명은 없다.
리소스를 바꾸는 건 머지 후 apply뿐이다.
콘솔 사용자의 이벤트를 받는 collector는 토큰 시크릿과 state 버킷을 읽지 못한다.

## 밖으로 나가는 데이터

| 어디로 | 무엇이 |
|---|---|
| GitHub | 변경 이벤트(리소스 ID, 다듬은 CloudTrail 이벤트, 바꾼 사람 ARN), 생성된 코드 |
| Claude API | 다듬은 CloudTrail 이벤트(요청·응답 값), 생성된 HCL(태그·설명 같은 설정값), 참조 표, 인프라 레포의 기존 `.tf` 일부 |
| Slack | 요약, PR 링크, 옮기지 못한 이벤트 이름과 이유 |

Claude API로 보내지 않으려면 `CONSOLE_TO_CODE_LLM=off`로 둔다.
다루는 타입이 많아지면 민감한 설정값이 PR에 보일 가능성도 커진다. 인프라 레포는 비공개로 두는 것을 권장한다.

## 한계와 범위 밖

- apply는 하지 않는다.
- 이미 코드로 관리 중인 리소스를 콘솔에서 고친 경우(드리프트)는 다루지 않는다. 다만 `Put…`으로 새 하위 리소스가 생기면 잡힌다. 예: 버킷 정책.
- 콘솔에서 지운 리소스는 다루지 않는다.
- API 호출 하나가 리소스 여러 개를 만들면(EC2 인스턴스 → ENI·볼륨) Claude가 고른 것만 가져온다. 나머지는 Terraform에서도 보통 따로 선언하지 않는다.
- import를 지원하지 않는 Terraform 리소스는 "직접 옮겨야 함"으로 끝난다.
- 이름도 없고 prefix 리소스와도 이어지지 않는 이벤트는 버려진다. 자기 이름 키를 못 알아보는 서비스도 있다 (ECS 작업 정의의 `family` 등).
- 이미 관리 중인지는 같은 타입·ID가 state에 있는지로만 본다. state ID가 import ID와 다른 타입(`aws_route` 등)은 이 확인을 지나칠 수 있다.
- Event history는 몇 분 늦게 반영될 수 있다. 그래서 크기 때문에 ID만 보낸 이벤트는 못 찾을 수 있다.
