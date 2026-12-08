# 설계와 흐름

```mermaid
flowchart TD
  subgraph A["A · 감지 (AWS)"]
    eb["CloudTrail → EventBridge<br/>콘솔 쓰기 호출만 통과"]
    collector["collector Lambda<br/>리소스로 바꿔 사람별로 묶기"]
    ddb[("DynamoDB<br/>1분 조용해질 때까지 대기")]
    flusher["flusher Lambda<br/>1분마다 묶음 전송"]
  end
  subgraph B["B · 코드 생성 (GitHub Actions)"]
    gen["import 블록 + generate-config-out"]
    llm["Claude로 정리"]
    check{"plan · lint 검증"}
  end
  console["콘솔에서 리소스 생성"] --> eb --> collector --> ddb --> flusher
  flusher -- "repository_dispatch" --> gen --> llm --> check
  check -- "문제 있음 (최대 3회)" --> llm
  check -- "통과" --> pr["PR + Slack DM"]
  check -- "3회 안에 못 고침" --> draft["draft PR + Slack DM"]
  pr --> merge["리뷰 · 머지"]
  draft --> merge
  merge --> apply["기존 apply 파이프라인이 import 적용"]
```

## A · 감지 (`src/detector/`, `terraform/`의 lambda·eventbridge·dynamodb 모듈)

1. **EventBridge 규칙**: CloudTrail이 기록한 API 호출 중 `sessionCredentialFromConsole`이 `"true"`인 쓰기 호출만 받는다.
   IAM 같은 글로벌 서비스 이벤트는 us-east-1로만 오므로, 그 리전 규칙이 메인 리전(ap-northeast-2) 기본 버스로 전달한다.
2. **collector Lambda**: 이벤트를 Terraform 리소스(`mapping.py`)로 바꾸고, `계정#범위#사람` 키로 DynamoDB에 모은다.
   `watch_name_prefixes`를 정하면 이름이 그 prefix로 시작하는 리소스만 남긴다. 버킷 설정·역할 정책·보안 그룹 규칙처럼 딸린 리소스는 부모(버킷·역할·보안 그룹) 이름으로 판단하고, 걸러진 건 `"filtered": true` 로그로 남는다.
   지원하지 않는 이벤트는 로그에 `"unsupported": true`로 남긴다.
3. **flusher Lambda** (1분마다): 1분 동안 새 변경이 없는 묶음을 꺼내, 이미 코드로 관리 중인 리소스를 표시하고(`state_index.py`),
   [계약](../contract/change-event.schema.json) 형식의 JSON으로 만들어 인프라 레포에 `repository_dispatch`를 보낸다.
   전송에 실패하면 묶음을 되돌려 놓고 다음 주기에 다시 보낸다.

## B · 코드 생성 (`src/generator/`, `workflows/`)

인프라 레포의 GitHub Actions에서 돈다. AWS에는 읽기 전용 역할로만 접근한다.

1. `import` 블록을 만들고 `terraform plan -generate-config-out`으로 날것의 HCL을 얻는다.
2. Claude가 기본값·null을 지우고, 같은 루트의 ID는 참조로, 다른 루트의 ID는 주석으로 바꾼다.
3. `terraform fmt`, lint(금지된 인라인 인자, 리소스 주소 일치), plan 검증(모든 리소스가 import만 되고 변경 없음)을 한다.
   문제가 있으면 문제 목록을 다시 Claude에 넘겨 최대 3회 고친다.
4. 결과를 `imported/<계정>/<리전 또는 global>/<change_id>.tf` 한 파일로 합치고 PR을 만든다.

인프라 레포에 `.console-to-code.toml`이 있으면 먼저 **모듈 모드**를 시도한다. 기존 루트에, 그 레포의 모듈 폴더 형식대로 넣고
다른 리소스 ID는 모듈 출력으로 넘긴다. 못 하면 위의 `imported/` 방식으로 만든다. 자세한 내용은 [모듈 모드](module-mode.md).

### 결과 상태

| 상태 | 뜻 | 결과 |
|---|---|---|
| `ok` | lint와 plan 검증 통과 | 일반 PR + 바꾼 사람에게 DM + 기록 채널 |
| `needs_human` | 3회 안에 못 고침 | draft PR + DM + 기록 채널 |
| `skipped` | 모든 리소스가 이미 코드로 관리 중 | 아무것도 안 함 |
| `failed` | 생성 단계나 PR 생성 실패 | 기록 채널에만 남기고 워크플로 실패 |

## 1단계 범위

- 콘솔에서 **새로 만든** 리소스만. 이미 코드로 관리 중인 리소스를 콘솔에서 고친 경우(드리프트)는 2단계.
- 지원 이벤트: 보안 그룹과 규칙, S3 버킷과 버킷 설정 4종, IAM 역할·정책·정책 연결·인라인 정책.
  [1일차](day1.md) 집계를 보고 `src/detector/mapping.py`의 `HANDLERS`를 고치세요.

## 알아둘 점

- **판정은 plan이 한다.** LLM 결과는 `import N, add 0, change 0, destroy 0` + lint 통과일 때만 일반 PR이 되고, 아니면 draft PR로 사람에게 넘어갑니다.
- **중복 관리 금지 lint.** `aws_security_group`의 `ingress`/`egress`, `aws_iam_role`의 `managed_policy_arns`처럼 별도 리소스와 겹치는 인라인 인자는 plan이 깨끗해도 막습니다 (`src/generator/verify.py`).
- **LLM으로 보내는 내용.** 생성된 HCL(리소스 설정값)과 다른 state의 리소스 주소가 Claude API로 갑니다. 사내 정책상 외부 전송이 안 되면 `CONSOLE_TO_CODE_LLM=off`로 두세요.
- **권한.** 읽기 전용 역할은 우선 `ReadOnlyAccess`로 시작합니다. 지원 타입이 정해지면 필요한 Describe/Get/List로 좁히세요.
- **이름.** 레포 이름은 clickops-codifier지만, AWS 리소스·워크플로·도구 이름은 `console-to-code`를 씁니다.
