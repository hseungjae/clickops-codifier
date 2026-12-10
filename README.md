# clickops-codifier

콘솔에서 누군가 AWS 리소스를 만들면, 그걸 Terraform 코드로 옮긴 PR을 만들어 본인에게 보내는 봇.
봇은 PR까지만 만들고 apply는 하지 않습니다. 머지하면 기존 apply 파이프라인이 import를 적용합니다.

```
콘솔 변경 → CloudTrail → EventBridge
  → [A 감지]       사람별로 묶었다가 1분 조용해지면 GitHub로 전달
  → [B 코드 생성]  매핑 없는 리소스는 Claude가 타입·import ID 추론 → 코드가 검증
                   import + generate-config-out → Claude로 정리 → plan·lint 검증
  → PR (바꾼 사람이 리뷰어) + Slack DM
```

## 폴더

| 경로 | 담당 | 내용 |
|---|---|---|
| `docs/` | 둘 다 | 구조, 설치, 모듈 모드 |
| `contract/` | 둘 다 | A → B 변경 이벤트 형식 (JSON Schema + 예시). 바꾸면 `schema_version`을 올린다 |
| `src/detector/` | A | 감지 Lambda 코드. `mapping.py`의 `HANDLERS`가 바로 매핑하고, 그 밖의 생성 이벤트는 원본을 보낸다 |
| `src/generator/` | B | 코드 생성기 (타입·ID 추론, 생성, Claude 정리, 검증, PR·Slack) |
| `workflows/` | B | 코드 생성기를 돌리는 GitHub Actions 워크플로 |
| `terraform/` | 둘 다 | 이 프로젝트의 AWS 리소스 전체. 서비스별 모듈 (cloudtrail, dynamodb, secretsmanager, lambda, eventbridge, iam, monitoring) |
| `tests/` | 둘 다 | AWS·Terraform·API 없이 도는 단위 테스트. `fixtures/`에 실제 CloudTrail 이벤트 21개 |

`src/generator/`와 `workflows/`는 이 레포에서 돌지 않습니다. 인프라 레포에 복사해서 씁니다.

## 문서

- [아키텍처](docs/architecture.md): 구성 요소, 데이터 흐름, 권한, 밖으로 나가는 데이터
- [설치](docs/setup.md): 감지기 배포, 코드 생성기 설치, 레포 변수·시크릿, 동작 확인
- [모듈 모드](docs/module-mode.md): `.console-to-code.toml`로 기존 루트에 그 레포의 폴더 형식대로 넣기

## 테스트

```bash
python3 -m unittest discover -s tests
```
