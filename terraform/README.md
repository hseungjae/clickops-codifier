# terraform

이 프로젝트에 쓰는 AWS 리소스를 한 번에 만들고 지우는 루트. 서비스별로 모듈 폴더를 나눴다.

## 쓰는 법

```bash
cd terraform
cp backend.hcl.example backend.hcl            # state 버킷 정보
cp terraform.tfvars.example terraform.tfvars  # 값 채우기
terraform init -backend-config=backend.hcl
terraform apply
```

apply 후 GitHub 토큰 값을 시크릿에 넣는다. state에 평문으로 남지 않게 Terraform 밖에서, 콘솔 말고 CLI로 넣는다 (이 봇이 잡으러 온다).

```bash
aws secretsmanager put-secret-value \
  --secret-id "$(terraform output -raw github_token_secret_arn)" \
  --secret-string "$GITHUB_TOKEN"
```

다시 만들 때는 `terraform destroy` → `terraform apply` 후 토큰 값만 다시 넣으면 된다.
시크릿은 복구 대기 없이 지워지므로 같은 이름으로 바로 다시 만들 수 있다.

## 파일

| 파일 | 내용 |
|---|---|
| `provider.tf` | Terraform·provider 버전, 메인 리전 provider, us-east-1 provider (IAM 이벤트 전달용) |
| `backend.tf` | S3 backend. 버킷 정보는 `backend.hcl`로 넣는다 |
| `variables.tf` | 루트 변수. 값은 `terraform.tfvars`에 |
| `data.tf` | 현재 계정 ID |
| `main.tf` | 모듈 호출 |
| `outputs.tf` | 토큰 시크릿 ARN, 읽기 전용 역할 ARN, 테이블·로그 그룹 이름, CloudTrail 버킷, 알람 토픽, collector 실패 큐 |

## 모듈

| 폴더 | 만드는 것 |
|---|---|
| `cloudtrail/` | CloudTrail 트레일과 로그 버킷. `create_cloudtrail = true`일 때만 |
| `dynamodb/` | 묶음 저장소 `console-to-code-groups` |
| `secretsmanager/` | GitHub 토큰 시크릿 (값은 비어 있음) |
| `lambda/` | collector·flusher 함수, 함수별 실행 역할, 로그 그룹, collector 실패 큐. `src/detector/`를 zip으로 묶어 올린다 |
| `eventbridge/` | 콘솔 변경 → collector, us-east-1 → 메인 리전 전달, 1분마다 flusher, Lambda 호출 권한 |
| `iam/` | GitHub Actions가 plan을 돌릴 읽기 전용 역할. `create_github_oidc_provider = true`면 OIDC 공급자도 |
| `monitoring/` | 알람 3개와 알람이 가는 SNS 토픽. `alert_email`이 있으면 메일 구독도 |

모듈마다 `var.tf`(입력), `outputs.tf`(출력), 리소스 파일로 나뉜다.

## 새 계정에서 만들 때

- CloudTrail 트레일이 없으면 `create_cloudtrail = true`. 트레일이 있어야 EventBridge로 API 호출 이벤트가 온다.
- GitHub OIDC 공급자가 없으면 `create_github_oidc_provider = true`. 계정에 하나만 있을 수 있고 destroy하면 같이 지워진다.

## 코드 밖에 남는 것

- GitHub 토큰 값 (위의 CLI)
- `backend.hcl`, `terraform.tfvars`의 실제 값 (레포에 올리지 않음)
- GitHub App, Slack 앱, 인프라 레포 변수·시크릿 ([설치 문서](../docs/setup.md))

다른 계정에도 PR을 만들려면, 그 계정에서는 `iam` 모듈만 쓰는 루트를 따로 apply하면 된다.
