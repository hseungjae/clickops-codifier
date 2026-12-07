# console-to-code

콘솔에서 누군가 리소스를 만들면, 그걸 Terraform 코드로 옮긴 PR을 만들어 본인에게 보내는 봇.

```
콘솔 변경 → CloudTrail → EventBridge (메인 리전 + us-east-1 전달)
  → [A] collector Lambda: 콘솔 변경만 골라 DynamoDB에 사람별로 묶기
  → [A] flusher Lambda (2분마다): 10분 조용해진 묶음 → 변경 이벤트 JSON → repository_dispatch
  → [B] GitHub Actions: import 블록 → generate-config-out → Claude로 정리 → plan·lint 검증 (최대 3회)
  → PR (바꾼 사람을 리뷰어로) + Slack DM / 채널 기록
  → 머지 후 기존 apply 파이프라인이 import 적용 (봇은 apply 안 함)
```

## 폴더

| 경로 | 담당 | 내용 |
|---|---|---|
| `contract/` | 둘 다 | A → B 계약 (JSON Schema + 예시). 바꾸면 `schema_version`을 올린다 |
| `detector/src/` | A | Lambda 코드. `mapping.py`에 이벤트 → 리소스 매핑을 추가해 나간다 |
| `detector/terraform/` | A | EventBridge, Lambda, DynamoDB, Secrets Manager |
| `generator/` | B | 인프라 레포 **루트에 그대로 복사**한다 (`.github/workflows/`, `tools/console_to_code/`) |
| `generator/bootstrap/` | B | 대상 계정마다 한 번 적용하는 읽기 전용 역할 |

## 1단계 범위

- 콘솔에서 **새로 만든** 리소스만. 이미 코드로 관리 중인 리소스를 콘솔에서 고친 경우(드리프트)는 2단계.
- 지원 이벤트: 보안 그룹과 규칙, S3 버킷과 버킷 설정 4종, IAM 역할·정책·정책 연결·인라인 정책.
  1일차 집계를 보고 `detector/src/mapping.py`의 `HANDLERS`를 고치세요.

## 1일차: 무엇을 지원할지 데이터로 정하기

지난 90일 동안 콘솔에서 일어난 변경을 Athena로 집계한다 (CloudTrail 테이블 구성에 따라 컬럼명 조정).

```sql
SELECT eventsource, eventname, count(*) AS cnt
FROM cloudtrail_logs
WHERE sessioncredentialfromconsole = 'true'
  AND readonly = 'false'
  AND eventtime > to_iso8601(current_timestamp - interval '90' day)
GROUP BY 1, 2 ORDER BY cnt DESC LIMIT 30;
```

같은 날 샌드박스에서 보안 그룹을 하나 만들어 보고 실제 CloudTrail 레코드를 확인하세요.
특히 `sessionCredentialFromConsole` 값이 `"true"` 문자열로 오는지 봐야 EventBridge 규칙이 맞습니다.

## 설치 순서

### 사전 조건

- CloudTrail 트레일(관리 이벤트)이 켜져 있을 것. EventBridge는 트레일이 기록하는 API 호출을 받는다.
- 대상 계정에 GitHub OIDC 공급자가 있을 것.

### A. 감지기 배포

```bash
cd detector/terraform
cp sandbox.tfvars.example sandbox.tfvars   # 값 채우기
terraform init && terraform apply -var-file=sandbox.tfvars
```

GitHub 토큰을 시크릿에 넣는다. 인프라 레포에 Contents 읽기·쓰기 권한이 있는 fine-grained 토큰이면 된다.
콘솔이 아니라 CLI로 넣으세요 (이 봇이 잡으러 옵니다).

```bash
aws secretsmanager put-secret-value \
  --secret-id "$(terraform output -raw github_token_secret_arn)" \
  --secret-string "$GITHUB_TOKEN"
```

state 버킷이 다른 계정에 있으면, 그 버킷 정책에서 `console-to-code-lambda` 역할의 읽기를 허용해야 합니다.

### B. 코드 생성기 설치

1. `generator/` 안의 내용을 인프라 레포 루트에 복사한다.
2. 대상 계정마다 `generator/bootstrap/readonly-role.tf`를 적용한다 (`github_repo` 변수 지정).
3. GitHub App을 만들어 레포에 설치한다. 권한: Contents 읽기·쓰기, Pull requests 읽기·쓰기.
   봇이 만든 PR에서도 plan CI가 돌게 하려고 `GITHUB_TOKEN` 대신 앱 토큰을 씁니다.
4. Slack 앱을 만들고 `chat:write`, `im:write` 권한을 준 뒤 기록 채널(예: `#console-to-code-dev`)에 초대한다.
5. 레포 변수와 시크릿을 설정한다.

| 종류 | 이름 | 예시 / 설명 |
|---|---|---|
| 변수 | `CONSOLE_TO_CODE_APP_ID` | GitHub App ID |
| 시크릿 | `CONSOLE_TO_CODE_APP_KEY` | GitHub App 개인 키 |
| 시크릿 | `ANTHROPIC_API_KEY` | 없으면 LLM 정리 없이 동작 (대부분 draft PR이 됨) |
| 시크릿 | `SLACK_BOT_TOKEN` | `xoxb-...` |
| 변수 | `SLACK_CHANNEL` | 모든 결과를 남길 채널. 예: `#console-to-code-dev` |
| 변수 | `TF_STATE_BUCKET` | state 버킷 이름 |
| 변수 | `TF_STATE_BUCKET_REGION` | 기본 `ap-northeast-2` |
| 변수 | `TF_STATE_LOCK_TABLE` | DynamoDB 잠금을 쓰면 테이블 이름. 비우면 `use_lockfile` (Terraform 1.10+) |
| 변수 | `TERRAFORM_VERSION` | 조직에서 쓰는 버전. 기본 `~1.11` |
| 변수 | `CONSOLE_TO_CODE_REVIEWERS` | 바꾼 사람을 모를 때 지정할 리뷰어 (쉼표 구분) |
| 변수 | `CONSOLE_TO_CODE_STYLE_SAMPLE` | 스타일 참고용 .tf 파일 경로 (선택) |
| 변수 | `CONSOLE_TO_CODE_LLM` | `off`로 두면 LLM 정리를 끈다 (1주차 B) |

생성된 코드는 `imported/<계정>/<리전 또는 global>/`에 쌓입니다. 계정·범위마다 state가 하나씩 생깁니다.

## 테스트

로컬 (AWS·Terraform·API 없이):

```bash
python3 -m unittest discover -s detector/tests
python3 -m unittest discover -s generator/tests
```

워크플로만 따로 (A 없이): Actions에서 `console-to-code`를 수동 실행하고
`contract/example-change.json`의 ID를 샌드박스에 실제로 있는 리소스로 바꿔 넣으세요.

전체 연결: 샌드박스 콘솔에서 보안 그룹을 만들고 인바운드 규칙을 추가한 뒤 15분 안에 PR과 DM이 오는지 확인.
지원하지 않는 콘솔 변경은 collector 로그에 `"unsupported": true`로 남으니 Logs Insights로 모아 보세요.

## 알아둘 점

- **판정은 plan이 한다.** LLM 결과는 `import N, add 0, change 0, destroy 0` + lint 통과일 때만 일반 PR이 되고, 아니면 draft PR로 사람에게 넘어갑니다.
- **중복 관리 금지 lint.** `aws_security_group`의 `ingress`/`egress`, `aws_iam_role`의 `managed_policy_arns`처럼 별도 리소스와 겹치는 인라인 인자는 plan이 깨끗해도 막습니다 (`verify.py`).
- **글로벌 서비스.** IAM 이벤트는 us-east-1로만 오므로 그 리전 규칙이 메인 리전 버스로 전달합니다.
- **LLM으로 보내는 내용.** 생성된 HCL(리소스 설정값)과 다른 state의 리소스 주소가 Claude API로 갑니다. 사내 정책상 외부 전송이 안 되면 `CONSOLE_TO_CODE_LLM=off`로 두세요.
- **권한.** 읽기 전용 역할은 우선 `ReadOnlyAccess`로 시작합니다. 지원 타입이 정해지면 필요한 Describe/Get/List로 좁히세요.
