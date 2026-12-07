# 설치

## 사전 조건

- CloudTrail 트레일(관리 이벤트)이 켜져 있을 것. EventBridge는 트레일이 기록하는 API 호출을 받는다.
- 대상 계정에 GitHub OIDC 공급자가 있을 것.

## A. 감지기 배포

```bash
cd terraform/detector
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

## B. 코드 생성기 설치

1. 워크플로와 코드를 인프라 레포에 복사한다. 워크플로는 `tools/console_to_code/` 경로를 기준으로 동작합니다.

   ```bash
   INFRA=../infra   # 인프라 레포 경로
   mkdir -p "$INFRA/.github/workflows" "$INFRA/tools/console_to_code"
   cp workflows/console-to-code.yml "$INFRA/.github/workflows/"
   cp src/generator/*.py src/generator/requirements.txt "$INFRA/tools/console_to_code/"
   ```

2. 대상 계정마다 읽기 전용 역할을 만든다.

   ```bash
   cd terraform/readonly-role
   terraform init && terraform apply -var github_repo=<org>/<인프라 레포>
   ```

3. GitHub App을 만들어 인프라 레포에 설치한다. 권한: Contents 읽기·쓰기, Pull requests 읽기·쓰기.
   봇이 만든 PR에서도 plan CI가 돌게 하려고 `GITHUB_TOKEN` 대신 앱 토큰을 씁니다.
4. Slack 앱을 만들고 `chat:write`, `im:write` 권한을 준 뒤 기록 채널(예: `#console-to-code-dev`)에 초대한다.
5. 인프라 레포에 변수와 시크릿을 설정한다.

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
| 변수 | `CONSOLE_TO_CODE_LLM` | `off`로 두면 LLM 정리를 끈다 |

생성된 코드는 인프라 레포의 `imported/<계정>/<리전 또는 global>/`에 쌓입니다. 계정·범위마다 state가 하나씩 생깁니다.
