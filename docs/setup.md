# 설치

봇은 두 부분으로 나뉜다. A(감지기)는 AWS에 배포하고, B(코드 생성기)는 인프라 레포에 복사해서 설치한다.

## 1. 감지기 배포 (AWS)

Terraform 1.10 이상과 tfstate를 둘 S3 버킷이 필요하다.

```bash
cd terraform
cp backend.hcl.example backend.hcl            # state 버킷과 키
cp terraform.tfvars.example terraform.tfvars  # 아래 값 채우기
terraform init -backend-config=backend.hcl
terraform apply
```

`terraform.tfvars`에서 정할 값:

| 변수 | 설명 |
|---|---|
| `state_bucket` | 인프라 레포의 state가 있는 버킷. 여기 state에 있는 리소스는 "이미 코드로 관리 중"으로 보고 건너뛴다 |
| `github_repo` | 봇을 설치할 인프라 레포 (`owner/name`) |
| `github_repo_immutable` | 레포가 OIDC immutable subject를 쓰면 필요하다. `gh api repos/<레포>/actions/oidc/customization/sub`로 확인한다 |
| `watch_name_prefixes` | 이름이 이 prefix로 시작하는 리소스만 PR로 만든다. 비우면 전부. 이름이 없는 리소스(경로 등)는 가리키는 부모의 이름으로 본다 |
| `watch_unknown_events` | 기본 `true`. `mapping.py`의 `HANDLERS`에 없는 리소스도 Claude 추론으로 옮긴다. `false`면 `HANDLERS`에 있는 것만 |
| `ignored_events` | 무시할 생성 이벤트. `"CreateDefaultVpc"`나 `"ec2:CreateDefaultVpc"` 형식, `*` 가능. 콘솔이 화면용으로 부르는 생성 호출이 보이면 넣는다 |
| `identity_map` | 사람 이름 → GitHub·Slack ID. 키는 IAM 사용자 이름, SSO면 이메일. 없으면 리뷰어는 `CONSOLE_TO_CODE_REVIEWERS`로 가고 DM은 안 간다 |
| `create_cloudtrail`, `create_github_oidc_provider` | 계정에 CloudTrail 트레일이나 GitHub OIDC 공급자가 없으면 `true` |
| `alert_email` | 알람(콘솔 변경이 PR로 이어지지 못함)을 받을 이메일. apply 후 받은 메일에서 구독을 확인해야 한다 |

apply가 끝나면 GitHub 토큰을 시크릿에 넣는다. flusher가 이 토큰으로 인프라 레포에 `repository_dispatch`를 보낸다.
인프라 레포 하나에 Contents 읽기·쓰기 권한만 준 fine-grained 토큰이면 된다.

```bash
read -s GITHUB_TOKEN
aws secretsmanager put-secret-value \
  --secret-id "$(terraform output -raw github_token_secret_arn)" \
  --secret-string "$GITHUB_TOKEN" && unset GITHUB_TOKEN
```

토큰이 만료되면 감지는 되지만 PR이 안 나오고 `console-to-code-flush-failed` 알람이 울린다.
만료 전에 새 토큰을 같은 시크릿에 넣는다. 묶음은 1·2·4·…분 간격으로 약 4시간 동안 다시 보내고, 그동안 새 토큰을 넣으면 그대로 이어진다.

state 버킷이 다른 계정에 있으면, 그 버킷 정책에서 `console-to-code-lambda` 역할의 읽기를 허용한다.
모듈 구성은 [terraform/README.md](../terraform/README.md)에 있다.

## 2. 코드 생성기 설치 (인프라 레포)

1. 워크플로와 코드를 인프라 레포에 복사한다. 워크플로는 `tools/console_to_code/` 경로를 기준으로 동작한다.

   ```bash
   INFRA=../infra   # 인프라 레포 경로
   mkdir -p "$INFRA/.github/workflows" "$INFRA/tools/console_to_code"
   cp workflows/console-to-code.yml "$INFRA/.github/workflows/"
   cp src/generator/*.py src/generator/requirements.txt "$INFRA/tools/console_to_code/"
   ```

2. GitHub App을 만든다 (Settings → Developer settings → GitHub Apps → New GitHub App).
   - 권한: Contents 읽기·쓰기, Pull requests 읽기·쓰기. Webhook은 끈다.
   - 만든 뒤 App ID를 적어 두고, 같은 페이지 맨 아래 **Private keys**에서 개인 키(`.pem`)를 만든다.
   - **Install App**으로 인프라 레포에 설치한다. 빠뜨리면 워크플로 첫 단계가 `Not Found`로 실패한다.

   `GITHUB_TOKEN` 대신 앱 토큰을 쓰는 이유는, 기본 토큰으로 만든 PR에서는 팀의 plan CI 같은 다른 워크플로가 돌지 않기 때문이다.

3. 인프라 레포에 변수와 시크릿을 넣는다.

   | 종류 | 이름 | 값 |
   |---|---|---|
   | 변수 | `CONSOLE_TO_CODE_APP_ID` | GitHub App ID |
   | 시크릿 | `CONSOLE_TO_CODE_APP_KEY` | 개인 키 파일 내용 전체 |
   | 변수 | `TF_STATE_BUCKET` | state 버킷 이름 |
   | 시크릿 | `ANTHROPIC_API_KEY` | Claude API 키. 없어도 돌지만 대부분 draft PR이 되고 모듈 모드도 거의 통과하지 못한다. `HANDLERS` 밖의 리소스는 전부 "직접 옮겨야 함"이 된다 |

   선택:

   | 종류 | 이름 | 값 |
   |---|---|---|
   | 변수 | `CONSOLE_TO_CODE_REVIEWERS` | 바꾼 사람을 모를 때 지정할 리뷰어 (쉼표 구분) |
   | 시크릿 | `SLACK_BOT_TOKEN` | `xoxb-...`. 앱에 `chat:write`, `im:write` 권한을 주고 기록 채널에 초대한다 |
   | 변수 | `SLACK_CHANNEL` | 모든 결과를 남길 채널. 한글 이름이면 채널 ID(`C0123ABCD`)를 넣는다 |
   | 변수 | `TF_STATE_BUCKET_REGION` | 기본 `ap-northeast-2` |
   | 변수 | `TF_STATE_LOCK_TABLE` | DynamoDB 잠금 테이블. 비우면 `use_lockfile`을 쓴다 |
   | 변수 | `TERRAFORM_VERSION` | 기본 `~1.11` |
   | 변수 | `CONSOLE_TO_CODE_STYLE_SAMPLE` | 스타일 참고용 `.tf` 파일 경로 |
   | 변수 | `CONSOLE_TO_CODE_LLM` | `off`로 두면 Claude 정리를 끈다 |

4. 생성된 코드를 기존 루트에 넣으려면 인프라 레포 맨 위에 `.console-to-code.toml`을 둔다. 형식은 [모듈 모드](module-mode.md)에 있다.
   이 파일이 없으면 `imported/<계정>/<리전 또는 global>/` 아래 별도 루트에 만든다.

## 3. 동작 확인

- **단위 테스트:** `python3 -m unittest discover -s tests`. AWS·Terraform·API 없이 돈다.
- **워크플로만:** 인프라 레포 Actions에서 `console-to-code`를 수동 실행한다.
  `change_json`에는 [`contract/example-change.json`](../contract/example-change.json)의 ID를 실제 리소스로 바꿔 넣는다.
- **전체:** 콘솔에서 prefix로 시작하는 보안 그룹(`HANDLERS`)과 로그 그룹(Claude 추론)을 만들고 5분 안에 PR이 오는지 본다.

PR이 안 오면 이 순서로 확인한다.

| 어디 | 무엇을 보나 |
|---|---|
| `/aws/lambda/console-to-code-collector` 로그 | `queued`(HANDLERS 리소스)나 `queued_event`(원본 이벤트)면 감지 성공. `pending: true`는 이름이 없어 flusher가 정한다. `filtered`는 prefix에 안 맞음, `unsupported`는 생성 이벤트가 아니거나 `ignored_events`에 걸림 |
| `/aws/lambda/console-to-code-flusher` 로그 | `dispatched`면 GitHub로 보낸 것. `filtered`는 이름 없는 이벤트가 prefix 리소스와 이어지지 않아 버린 것, `skipped`는 이미 관리 중인 리소스뿐인 묶음. `flush_failed`는 보내지 못한 것. WARNING이면 다시 보내는 중(`retry_at`), ERROR면 포기한 것으로 로그의 `change`를 워크플로 `change_json`에 넣어 다시 돌린다 ([실패했을 때](architecture.md#실패했을-때)) |
| `console-to-code-collector-failures` 큐 | collector가 처리하지 못한 콘솔 이벤트. 확인한 메시지는 지운다 |
| 인프라 레포 Actions | 실행 기록과 실패한 단계 |

## 결과

| 상태 | 뜻 | 결과 |
|---|---|---|
| `ok` | lint와 plan 검증 통과 (import만, 변경 0) | 일반 PR + 바꾼 사람에게 DM + 기록 채널 |
| `needs_human` | 3회 안에 문제를 못 고침 | draft PR + DM + 기록 채널 |
| `manual` | 가져올 리소스를 하나도 확정하지 못함 (추론 실패, import 실패, 비밀 값 타입 등) | PR 없이 "직접 옮겨야 함" DM + 기록 채널 |
| `skipped` | 모든 리소스가 이미 코드로 관리 중이거나 새 리소스가 아님 | 아무것도 안 함 |

PR을 만들 때도 옮기지 못한 변경이 있으면 PR 설명의 "직접 옮겨야 하는 변경"에 적는다.
| `failed` | 생성이나 PR 단계 실패 | 기록 채널에만 남기고 워크플로 실패 |

## 알아둘 점

- 봇은 plan까지만 한다. 머지한 뒤 apply는 팀의 apply 파이프라인(없으면 사람)이 한다.
- 리소스 종류는 가리지 않는다. 두 갈래로 처리한다. 자세한 흐름은 [아키텍처](architecture.md)에 있다.
  - `src/detector/mapping.py`의 `HANDLERS`에 있는 12종(보안 그룹·규칙, S3 버킷·설정, IAM 역할·정책 등)은 감지기가 바로 타입과 ID로 바꾼다.
  - 나머지 생성 이벤트는 원본을 보내고, 생성기에서 Claude가 타입과 import ID를 추론한다. 코드가 검증하고 import로 확인한 것만 쓴다.
  - 자주 나오는 타입을 빠르고 정확하게 하려면 `HANDLERS`에 추가한다.
- Claude API로 가는 데이터: 다듬은 CloudTrail 이벤트(요청·응답 값), 생성된 HCL(태그·설명 같은 설정값), 참조 표, 인프라 레포의 기존 `.tf` 일부.
  외부 전송이 안 되면 `CONSOLE_TO_CODE_LLM=off`로 둔다.
- 다루는 타입이 많아지면 민감한 설정값이 PR에 보일 가능성도 커진다. 인프라 레포는 비공개로 두는 것을 권장한다.
