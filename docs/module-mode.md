# 기존 루트에 모듈로 넣기 (모듈 모드)

상태: 구현됨 (2026-12-08). 인프라 레포에 `.console-to-code.toml`이 있을 때만 켜진다.

기본 방식(`imported/` 모드)은 콘솔 리소스를 `imported/<계정>/<범위>/` 아래 별도 루트에 파일 하나로 만든다.
state가 따로라서 VPC ID 같은 값은 하드코딩하고 주석만 단다. 모듈 모드는 리소스를 **기존 루트**에,
그 레포의 **폴더 형식**(모듈 폴더 + 변수 파일 + 출력 파일)대로 넣고, 값은 모듈 출력으로 넘긴다.

- 다른 리소스의 ID는 하드코딩하지 않고 모듈 출력으로 넘긴다 (`vpc_id = module.vpc.vpc_id`).
- 이름이 prefix 규칙을 따르면 변수로 바꾼다 (`"clickops-sg-test"` → `"${var.prefix}-sg-test"`).
- 모듈 모드로 못 하는 경우는 `imported/` 방식으로 만든다 (폴백). PR 설명에 이유가 남는다.

바꾸지 않는 것: 감지기(A), 계약(`contract/`), "plan이 import만, 변경 0이어야 일반 PR" 원칙.

## 예시: test-tf-code에서 콘솔로 보안 그룹을 만든 경우

`clickops-vpc`에 보안 그룹 `clickops-sg-test`와 22번 인바운드 규칙을 만들었다.

| 파일 | 변경 | 누가 쓰나 |
|---|---|---|
| `sg/sg_test.tf` | 새 파일. 보안 그룹과 규칙 | Claude |
| `sg/var.tf` | 새 파일. `prefix`, `vpc_id` | 코드 |
| `vpc/outputs.tf` | 새 파일. `vpc_id` 출력 | 코드 |
| `main.tf` | `module "sg"` 블록 추가 | 코드 |
| `imports_chg-20261208-101500-ab12cd.tf` | import 블록 | 코드 |

```hcl
# sg/sg_test.tf
resource "aws_security_group" "sg_test" {
  name        = "${var.prefix}-sg-test"
  description = "test"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "sg_test_tcp_22" {
  security_group_id = aws_security_group.sg_test.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22
}

# sg/var.tf (레포가 한 줄 선언을 쓰면 한 줄로)
variable "prefix" {}
variable "vpc_id" {}

# vpc/outputs.tf
output "vpc_id" {
  value = module.vpc.vpc_id
}

# main.tf (끝에 추가)
module "sg" {
  source = "./sg"
  prefix = var.prefix
  vpc_id = module.vpc.vpc_id
}

# imports_chg-20261208-101500-ab12cd.tf
import {
  to = module.sg.aws_security_group.sg_test
  id = "sg-…"
}
```

plan 결과는 `2 to import, 0 to add, 0 to change, 0 to destroy`여야 한다.

## 설정

인프라 레포 맨 위에 `.console-to-code.toml`을 둔다. 없으면 모듈 모드를 쓰지 않는다.
읽는 데 Python 3.11+의 `tomllib`을 쓴다 (워크플로는 3.12). 그보다 낮으면 `tomli`가 필요하다 (`requirements.txt`에 조건부로 들어 있다).

```toml
[[roots]]
path       = "."                               # 레포 안 루트 폴더
state_key  = "test-tf-code/terraform.tfstate"  # 이 루트의 state가 있는 키 (TF_STATE_BUCKET 안)
scopes     = ["ap-northeast-2", "global"]      # 받을 범위. global = IAM 같은 글로벌 서비스
prefix_var = "prefix"                          # 이름 규칙에 쓰는 루트 변수 (선택)
# account  = "123456789012"                    # 여러 계정을 다루는 레포면 지정 (선택)
# var_files = ["prod.tfvars"]                  # plan에 넘길 변수 파일. 루트 폴더 기준 (선택)

[module_dirs]                                  # 리소스 타입 → 모듈 폴더 (선택, 아래가 기본값)
sg  = ["aws_security_group", "aws_vpc_security_group_*_rule"]
s3  = ["aws_s3_bucket", "aws_s3_bucket_*"]
iam = ["aws_iam_*"]
# "modules/sg" 처럼 하위 폴더도 된다. 마지막 이름이 module 블록 이름이 된다.
```

설정 파일 형식이 틀리면 경고를 남기고 `imported/` 방식으로 만든다.

## 흐름

```
변경 이벤트
  → 1. 초안 만들기             (Terraform, 레포 밖 임시 루트)
  → 2. 대상 루트 정하기        (코드, state 버킷 조회)
  → 3. 배치 정하기             (코드)
  → 4. 기준 plan               (Terraform, 코드를 넣기 전)
  → 5. 참조 경로 찾기          (코드)
  → 6. 모듈 형태로 다시 쓰기    (Claude)
  → 7. 나머지 파일 쓰기·검사·plan (코드, Terraform)  ─ 문제 있음 → 6으로 (최대 3회)
  → 통과: PR / 실패: 파일을 원래대로 되돌리고 imported/ 방식으로 폴백
```

Claude가 하는 일은 6번 하나다. 어디에 무엇을 넣을지는 코드가 정한다.
Claude 입력에는 리소스 설정값(태그, 설명)이 그대로 들어가서 프롬프트 주입 여지가 있으므로,
Claude가 쓸 수 있는 범위를 리소스 파일 하나로 묶고 7번에서 검사한다.

### 1. 초안 만들기

Terraform은 루트 모듈 리소스에 대해서만 코드를 만든다. 모듈 주소로 시도하면 이렇게 실패한다 (Terraform 1.17.3).

```
Error: Configuration for import target does not exist
Resource module.m.random_id.x not found. Only resources within the root
module are eligible for config generation.
```

그래서 레포 밖 임시 폴더에 provider와 import 블록만 있는 루트를 만들어 `plan -generate-config-out`으로 초안을 얻는다.
provider 버전을 맞추려고 후보 루트의 `.terraform.lock.hcl`을 복사해 쓴다. state는 로컬에 생겼다가 버려진다.
루트의 import 블록이 `module.sg.aws_security_group.sg_test`처럼 모듈 안 리소스를 가리키는 건 된다.

초안에는 `arn`, `bucket_domain_name` 같은 계산 속성이 섞여 있어서 plan이 실패하는 일이 많다.
그래서 이 변경 리소스 자신의 ID·ARN은 import ID, 초안 코드의 `id`·`arn` 값, (plan이 되면) plan 결과에서 모은다.

### 2. 대상 루트 정하기

1. 변경의 계정·범위를 받는 루트를 후보로 고른다.
2. 초안의 하드코딩 ID·ARN 중 이 변경 리소스 자신의 것과 AWS 관리 정책 ARN을 빼고, state 버킷의 모든 `.tfstate`에서 찾는다.
3. 찾은 state 키가 후보 루트 하나의 `state_key`면 그 루트로 정한다. 여러 후보로 갈리면 폴백한다.
4. 후보 루트를 가리키는 참조가 없을 때:
   - state에 없는 리소스 ID(`vpc-`, `subnet-`, `sg-` 등)가 있거나 다른 state를 가리키면 폴백한다.
     코드 밖 인프라(예: 다른 VPC)에 붙은 리소스를 이 루트에 넣지 않기 위해서다.
   - 어느 state에도 없는 ARN은 보지 않는다 (자기 하위 경로, AWS 소유 ARN 등).
   - 참조가 전혀 없으면(예: S3 버킷) 후보가 하나일 때만 그 루트로 정한다.

### 3. 배치 정하기

리소스 타입을 `module_dirs`로 모듈 폴더에 대응시킨다. 한 변경의 리소스는 모두 같은 폴더여야 한다 (아니면 폴백).

| 상황 | 배치 |
|---|---|
| 폴더도 호출도 없음 | 새 모듈 폴더를 만든다. 루트에서 module 블록이 있는 첫 파일(없으면 `main.tf`) 끝에 `module` 블록을 추가한다 |
| 루트에서 `count`·`for_each` 없이 한 번만 호출됨 | 그 폴더에 새 파일을 추가한다. 새 변수가 생기면 변수 파일과 `module` 블록에 추가한다 |
| 여러 번 호출되거나 `count`·`for_each`로 호출됨 | 어느 인스턴스에 넣을지 정할 수 없으므로 폴백 |
| 폴더는 있는데 루트에서 호출하지 않음 | 폴백 |

- 리소스 주소는 `module.<이름>.<타입>.<이름>`. 이름은 `name_hint`로 짓고 대상 폴더 안에서 겹치지 않게 한다.
- 리소스 파일은 `<폴더>/<주 리소스 이름>.tf` (타입 이름이 가장 짧은 리소스. 보안 그룹 + 규칙이면 보안 그룹). 있으면 `_2`를 붙인다.
- 변수·출력 파일은 그 폴더에 이미 `variable`·`output` 블록이 있는 파일에 추가한다. 없으면 레포에서 많이 쓰는 이름
  (`variables.tf`·`var.tf`·`vars.tf`, `outputs.tf`·`output.tf`)으로 만든다.

### 4. 기준 plan

모듈 모드에서는 기존 루트 전체가 plan에 들어간다. 루트에 원래 드리프트가 있으면 "변경 0" 검사에 걸리므로,
코드를 넣기 전에 `terraform init`과 plan을 먼저 해 둔다. 이게 실패하면(이 루트를 CI에서 plan할 수 없으면) 폴백한다.

### 5. 참조 경로 찾기

대상 루트 state에서 찾은 ID마다 넘겨받을 방법을 정한다.

| ID가 있는 곳 | 처리 |
|---|---|
| 같은 변경의 다른 리소스 (보안 그룹 ↔ 규칙) | 같은 파일의 리소스 주소 (`aws_security_group.sg_test.id`) |
| 대상 모듈 안의 기존 리소스 | 모듈 안 주소 그대로 (`aws_s3_bucket.bucket.arn`) |
| 루트에 바로 있는 리소스 | 주소를 변수로 넘김 (`aws_vpc.main.id`) |
| 다른 모듈 안의 리소스 | 아래 방법으로 출력 경로를 찾아 변수로 넘김 |
| 다른 루트, state에 없음, 출력을 못 찾음 | 하드코딩 + 출처 주석 |

다른 모듈 안 리소스는 state 주소에서 출발한다. 예: `module.vpc.module.vpc.aws_vpc.this[0]`.

1. 모듈 경로(`vpc`, `vpc.vpc`)를 `terraform init`이 만든 `.terraform/modules/modules.json`으로 폴더에 대응시킨다.
2. 가장 안쪽 모듈의 `output` 중 그 속성을 내보내는 것을 찾는다. `try(…, null)`은 벗겨서 본다.
   `value = try(aws_vpc.this[0].id, null)` → `vpc_id`.
   목록 출력은 인덱스를 붙인다. `aws_subnet.public[*].id` → `public_subnets[1]`.
3. 바깥쪽으로 올라가며 같은 값을 내보내는 출력을 찾는다. 없으면 출력을 추가한다.
   단, 루트 밖(`../`) 공유 모듈이나 레지스트리 모듈에는 추가하지 않고 하드코딩으로 둔다.
4. 루트에서 쓸 식(`module.vpc.vpc_id`)과 대상 모듈 변수 이름이 나온다.
   변수 이름은 출력 이름, 목록 출력이면 `<타입>_<속성>` (`subnet_id`), 겹치면 `_2`.
   기존 `module` 블록이 이미 같은 식을 넘기고 있으면 그 변수를 쓴다.

출력은 `value` 식을 문자열로 맞춰 보는 정도로 찾는다. 맞지 않으면 하드코딩으로 떨어지므로 틀린 참조를 만들지는 않는다.

### 6. 모듈 형태로 다시 쓰기 (Claude)

입력: 대상 파일 경로와 리소스, 쓸 수 있는 변수와 prefix 값, 바꿀 리터럴 표, 그대로 둘 리터럴과 출처,
대상 폴더·이웃 모듈 폴더의 기존 파일 (스타일 참고), 초안 HCL.

할 일: `imported/` 모드의 정리 규칙(기본값·null 제거, 중복 관리 인자 금지, `jsonencode`)에 더해
리터럴을 변수·주소로 바꾸고, prefix 값으로 시작하는 문자열을 `"${var.prefix}-…"`로 바꾼다.

출력 형식은 같다: `{hcl, notes}`. `hcl`은 리소스 파일 하나의 내용이다.
변수 선언, 출력, `module` 블록, import 블록은 Claude가 쓰지 않는다.

### 7. 나머지 파일 쓰기, 검사, plan

시도마다 파일을 원래대로 되돌린 뒤 다시 쓴다. Claude가 실제로 쓴 변수만 선언하고 넘긴다.

| 파일 | 내용 |
|---|---|
| `<폴더>/<이름>.tf` | Claude가 쓴 리소스. 맨 위에 `# console-to-code <change_id>` 주석. `terraform fmt`는 이 파일에만 돌린다 |
| 변수 파일 | 새 변수 추가 (파일이 없으면 새로 만든다) |
| 참조한 모듈의 출력 파일 | 새 출력 추가 |
| `module` 블록이 있는 루트 파일 | 새 `module` 블록 추가, 또는 기존 `module` 블록 끝에 인자 추가 |
| 루트 `imports_<change_id>.tf` | import 블록. 변경마다 파일을 따로 둬서 PR끼리 덜 부딪히게 한다 |

검사 (`verify.py`):

- **바뀐 파일:** 위 파일만 바뀌어야 하고, 기존 파일은 줄을 더하기만 해야 한다 (쓰기 전 스냅숏과 비교).
- **Claude 파일:** `resource` 블록만, 받기로 한 리소스 주소만. `lifecycle`·`provisioner`·`connection` 금지
  (`ignore_changes`는 plan 차이를 가릴 수 있다). `var.`은 넘긴 목록에 있는 것만.
  `module.`·`data.`·`local.`·`path.` 참조와 파일 읽기 함수(`file()`, `templatefile()` 등) 금지.
  문자열·주석 안의 글자는 보지 않는다.
- **중복 관리 인자:** `imported/` 모드와 같은 금지 인라인 인자 목록.
- **plan:** 기대한 주소가 모두 import이고 `no-op`. 그 밖의 변경은 기준 plan에 똑같이 있던 것만 허용하고
  PR 설명에 "원래 있던 드리프트"로 적는다.

기존 루트가 CI에서 plan될 수 있어야 한다.

- test-tf-code처럼 provider에 `profile = "default"`가 박혀 있으면 러너에 그 프로필이 없어서 실패한다.
  워크플로가 `~/.aws/config`의 `[default]`에 `credential_process`를 써서, OIDC로 받은 환경 변수 자격 증명을 그대로 돌려준다.
  `credential_source = Environment`는 `role_arn` 없이 쓰면 Terraform provider(Go SDK)가 거부한다
  (`credential type credential_source requires role_arn`). 둘 다 직접 확인했다.
- helm·kubernetes 같은 AWS 밖 provider가 plan에 접속을 요구하는 루트는 기준 plan부터 실패한다. 이 경우 폴백한다.
- plan은 `-lock=false`로 돌린다. 읽기 전용 역할은 state 잠금 파일을 쓸 수 없다.

### 폴백

아래 경우는 바꾼 파일을 원래대로 되돌리고 `imported/` 방식으로 다시 만든다. PR 설명에 이유와 남은 문제가 적힌다.

- 설정 파일이 없거나 형식이 틀림, 이 계정·범위를 받는 루트가 없음
- `module_dirs`에 없는 리소스 타입, 한 변경에 여러 폴더가 섞임
- 초안을 만들지 못함, state 버킷을 읽지 못함, 대상 루트를 정하지 못함 (2단계)
- 배치할 수 없음 (3단계), 기준 plan 실패 (4단계)
- 3회 안에 검사와 plan을 통과하지 못함

### PR

- 제목은 같다. 설명에 넣은 곳(기존 루트·모듈 또는 별도 루트), 바뀐 파일, 넘겨받는 값 표, plan 요약, 드리프트, 폴백 이유,
  변경 이벤트 JSON이 들어간다.
- 모듈 모드에서는 바뀐 파일만 커밋한다. `terraform init`이 건드린 `.terraform.lock.hcl` 등은 올리지 않는다.
- 머지하면 팀의 apply 파이프라인이 그 루트를 apply하면서 import가 적용된다. import 블록 파일은 apply 후 지워도 되고 둬도 된다.
- 같은 루트에 봇 PR이 여러 개 열리면 `main.tf`, 변수 파일에서 충돌할 수 있다.
  충돌이 난 PR은 PR 설명의 변경 이벤트 JSON으로 수동 실행(`workflow_dispatch`)해서 다시 만든다.
- 워크플로의 동시 실행 그룹은 없앴다. 실행마다 main에서 자기 브랜치를 만들어서 동시에 돌아도 서로 파일을 건드리지 않고,
  GitHub 동시 실행 그룹은 대기 중인 실행을 하나만 남기고 취소해서 변경이 연달아 오면 이벤트를 잃기 때문이다.
  (실행 전에는 대상 루트를 알 수 없어서 루트 단위 그룹도 만들 수 없다.)

## 코드

| 파일 | 내용 |
|---|---|
| `src/generator/config.py` | `.console-to-code.toml` 읽기, 대상 루트 판정 |
| `src/generator/placement.py` | 배치, 참조 경로 찾기, 변수·출력·`module` 블록·import 파일 쓰기, 스냅숏·되돌리기 |
| `src/generator/codify.py` | 모드 선택, 임시 루트 초안, 기준 plan, 시도 반복, 폴백 |
| `src/generator/cleanup.py` | 모듈 모드 시스템 프롬프트와 입력 (`build_module_context`) |
| `src/generator/verify.py` | Claude 파일 검사, 바뀐 파일 검사, 기준 plan 비교 |
| `src/generator/hclutil.py` | 블록·속성 읽기, 리소스 이름 바꾸기, 문자열·주석을 뺀 코드 부분 |
| `src/generator/publish.py` | 모듈 모드 PR 설명, 바뀐 파일만 커밋 |
| `workflows/console-to-code.yml` | 기본 AWS 프로필, provider 캐시, 동시 실행 그룹 제거 |

## 확인한 것

- 단위 테스트 (`tests/test_module_mode.py`, 가짜 terraform): 설정·루트 판정, 배치(새 폴더, 기존 폴더, `count`·`for_each`),
  참조 경로(레지스트리 VPC 모듈의 실제 `outputs.tf` 일부로 `vpc_id`, `public_subnets[1]`, `vpc_arn`),
  검사, 기준 plan 비교, 모듈 모드 전체 흐름과 폴백 시 원래대로 되돌리기, PR 설명.
- 실제 Terraform 1.17.3 (AWS 호출 없음): test-tf-code 복사본에 새 `sg/` 모듈과 기존 `s3/` 모듈 변경을 써서 `terraform validate` 통과, 쓴 파일 `fmt` 통과.
- 실제 AWS 읽기 (plan만, apply 없음): test-tf-code 복사본에서 코드로 관리하지 않는 S3 버킷 하나를 대상으로 돌려
  모듈 모드 → 기존 `s3/` 폴더 → `1 to import, 0 to add, 0 to change, 0 to destroy` 확인. Claude 응답은 고정값으로 바꿔 끼웠다.
  이 과정에서 초안의 자기 ARN을 외부 참조로 보던 문제를 찾아 고쳤다.

## test-tf-code에서 아직 확인할 것

봇을 배포한 뒤 콘솔에서 해 볼 것. 위 확인과 달리 Claude와 GitHub까지 실제로 거친다.

| 콘솔에서 할 일 | 기대 결과 |
|---|---|
| `clickops-vpc`에 보안 그룹 + 인바운드 규칙 | 모듈 모드. `sg/` 새 폴더, `vpc/outputs.tf`, `main.tf`에 `module "sg"` |
| S3 버킷 생성 | 모듈 모드. 기존 `s3/` 폴더에 새 파일 |
| 다른 VPC(기본 VPC 등)에 보안 그룹 | 폴백. `imported/` |

## 남은 것

- 기존 코드의 인라인 관리와 겹치는지는 보지 않는다. 예: 모듈이 `aws_default_security_group`으로 관리하는 기본 보안 그룹에
  콘솔로 규칙을 추가한 경우. terraform-aws-modules/vpc는 `default_security_group_ingress`가 비어 있으면 `dynamic` 블록이
  0개라 기존 규칙을 건드리지 않는 것으로 보이지만, 실제로 확인하지는 않았다.
- 한 변경에 여러 모듈 폴더가 섞이면 폴백한다 (서비스별로 나눠 넣기는 아직 없음).
- import 블록 파일을 apply 후 봇이 지울지 (후속 PR) 사람이 지울지.
- 모듈 없이 루트에 리소스를 바로 쓰는 레포는 지금은 `imported/`로 간다. 루트에 `<서비스>.tf`로 넣을지는 정하지 않았다.
- state가 `TF_STATE_BUCKET` 하나에 있다고 가정한다. 루트마다 다른 버킷을 쓰는 레포는 아직 지원하지 않는다.
