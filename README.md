# clickops-codifier

콘솔에서 누군가 AWS 리소스를 만들면, 그걸 Terraform 코드로 옮긴 PR을 만들어 본인에게 보내는 봇.
봇은 PR까지만 만들고 apply는 하지 않습니다. 머지하면 기존 apply 파이프라인이 import를 적용합니다.

```
콘솔 변경 → CloudTrail → EventBridge
  → [A 감지]       사람별로 묶었다가 1분 조용해지면 GitHub로 전달
  → [B 코드 생성]  import + generate-config-out → Claude로 정리 → plan·lint 검증
  → PR (바꾼 사람이 리뷰어) + Slack DM
```

자세한 흐름은 [설계와 흐름](docs/architecture.md)에 있습니다.

## 폴더

| 경로 | 담당 | 내용 |
|---|---|---|
| `docs/` | 둘 다 | 설계, 설치, 1일차, 테스트 문서 |
| `contract/` | 둘 다 | A → B 변경 이벤트 형식 (JSON Schema + 예시). 바꾸면 `schema_version`을 올린다 |
| `src/detector/` | A | 감지 Lambda 코드. `mapping.py`에 이벤트 → 리소스 매핑을 추가해 나간다 |
| `src/generator/` | B | 코드 생성기 (생성, Claude 정리, 검증, PR·Slack) |
| `workflows/` | B | 코드 생성기를 돌리는 GitHub Actions 워크플로 |
| `terraform/` | 둘 다 | 이 프로젝트의 AWS 리소스 전체. 서비스별 모듈 (cloudtrail, dynamodb, secretsmanager, lambda, eventbridge, iam) |
| `tests/` | 둘 다 | AWS·Terraform·API 없이 도는 단위 테스트 |

`src/generator/`와 `workflows/`는 이 레포에서 돌지 않습니다. 인프라 레포에 복사해서 씁니다.

## 문서

- [설계와 흐름](docs/architecture.md): 단계별 동작, 결과 상태, 1단계 범위, 알아둘 점
- [설치](docs/setup.md): 감지기 배포, 코드 생성기 설치, 레포 변수·시크릿
- [1일차](docs/day1.md): 무엇을 지원할지 데이터로 정하기
- [테스트](docs/testing.md): 로컬 테스트부터 전체 연결 확인까지
- [모듈 모드](docs/module-mode.md): `.console-to-code.toml`이 있으면 `imported/` 대신 기존 루트에 그 레포의 폴더 형식대로 넣는다

## 테스트

```bash
python3 -m unittest discover -s tests
```
