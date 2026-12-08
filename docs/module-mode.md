# 모듈 모드

인프라 레포 맨 위에 `.console-to-code.toml`이 있으면 모듈 모드가 켜진다.
이 모드에서는 콘솔에서 만든 리소스를 `imported/` 별도 루트 대신 **기존 루트에** 넣는다.
넣을 때는 그 레포의 모듈 폴더 형식을 따르고, 다른 리소스의 ID는 하드코딩하지 않고 모듈 출력으로 넘긴다.
모듈 모드로 넣지 못하면 `imported/` 방식으로 만들고, 그 이유를 PR 설명에 남긴다.

## 설정

```toml
[[roots]]
path       = "."                               # 레포 안 루트 폴더
state_key  = "test-tf-code/terraform.tfstate"  # 이 루트의 state 키 (TF_STATE_BUCKET 안). backend의 key와 같아야 한다
scopes     = ["ap-northeast-2", "global"]      # 받을 범위. global = IAM 같은 글로벌 서비스
prefix_var = "prefix"                          # 이름 규칙에 쓰는 루트 변수 (선택)
# account  = "123456789012"                    # 여러 계정을 다루는 레포면 지정 (선택)
# var_files = ["prod.tfvars"]                  # plan에 넘길 변수 파일. 루트 폴더 기준 (선택)

[module_dirs]                                  # 리소스 타입 → 모듈 폴더 (선택, 아래가 기본값)
sg  = ["aws_security_group", "aws_vpc_security_group_*_rule"]
s3  = ["aws_s3_bucket", "aws_s3_bucket_*"]
iam = ["aws_iam_*"]
```

- `prefix_var`의 값이 `clickops`면, 이름 `"clickops-test"`는 `"${var.prefix}-test"`로 바뀐다.
- `module_dirs` 규칙에 없는 타입은 `imported/`로 간다. Claude가 추론한 새 타입(서브넷, 로그 그룹 등)도 같다.
  넓히려면 규칙을 추가한다. 예: `vpc = ["aws_subnet", "aws_route", "aws_route_table*", "aws_internet_gateway*", "aws_nat_gateway", "aws_eip"]`
- 대상 루트를 읽기 전용 역할로 `terraform init`·`plan`할 수 있어야 한다.
  provider에 `profile = "default"`가 있으면 워크플로가 그 프로필을 만들어 주지만, 다른 이름의 프로필은 만들어 주지 않는다.

## 결과 예시

test-tf-code에서 콘솔로 보안 그룹 `clickops-test`를 만들었을 때 나온 PR이다.

| 파일 | 변경 | 누가 쓰나 |
|---|---|---|
| `sg/clickops_test.tf` | 새 파일. 보안 그룹 (`vpc_id = var.vpc_id`) | Claude |
| `sg/var.tf` | 새 파일. `prefix`, `vpc_id` 변수 | 코드 |
| `vpc/outputs.tf` | `vpc_id` 출력 추가 | 코드 |
| `main.tf` | `module "sg"` 블록 추가 (`vpc_id = module.vpc.vpc_id`) | 코드 |
| `imports_<change_id>.tf` | import 블록 (`module.sg.aws_security_group.clickops_test`) | 코드 |

## 어떻게 정하나

1. **초안:** 레포 밖 임시 루트에서 `terraform plan -generate-config-out`으로 만든다.
   이 기능은 모듈 안 리소스에는 쓸 수 없어서 임시 루트를 쓴다.
2. **루트:** 초안 속 ID(VPC ID 등)가 어느 루트의 state에 있는지 보고 정한다.
   - 참조가 없으면(S3 버킷 등) 후보 루트가 하나일 때만 그 루트로 정한다.
   - 어느 state에도 없는 리소스를 가리키면(다른 VPC 등) 폴백한다.
3. **폴더:** `module_dirs`로 폴더를 정한다.
   - 폴더가 없으면 새 폴더와 새 `module` 블록을 만든다.
   - 루트에서 한 번 호출되는 폴더면 그 폴더 안에 새 파일을 만든다.
4. **참조:** state 주소에서 모듈 출력을 찾아 `module.vpc.vpc_id`처럼 넘긴다.
   - 출력이 없으면 루트 안 모듈에만 출력을 추가한다.
   - 그래도 안 되면 하드코딩하고 출처를 주석으로 단다.
5. **Claude:** 리소스 파일 하나만 쓴다. 변수, 출력, `module` 블록, import 블록은 코드가 쓴다.
6. **검사:**
   - 정해진 파일만 바뀌었는지, 기존 파일에는 줄이 더해지기만 했는지 본다.
   - Claude가 쓴 파일에는 `resource` 블록만 있어야 한다.
     `lifecycle`·`provisioner`, `data.`·`module.`·`local.` 참조, `file()` 같은 파일 읽기는 금지다.
   - plan은 import만 있고 변경이 0이어야 한다. 루트에 원래 있던 드리프트는 허용하고 PR에 따로 적는다.
   - 통과하지 못하면 문제 목록을 Claude에 다시 넘겨 최대 3회까지 시도한다.

## 폴백 (`imported/`로 가는 경우)

폴백할 때는 바꾼 파일을 원래대로 되돌린 뒤 `imported/` 방식으로 다시 만든다.

- 설정 파일 형식이 틀렸거나, 이 계정·범위를 받는 루트가 없다.
- `module_dirs`에 없는 리소스 타입이거나, 한 변경에 여러 폴더가 섞였다.
- 대상 루트를 정하지 못했다.
- 폴더가 `count`·`for_each`로 호출되거나, 여러 번 호출되거나, 호출되지 않는다.
- 코드를 넣기 전 기준 plan이 실패했다. AWS 밖 provider(helm 등)가 있는 루트가 그렇다.
- 3회 안에 검사와 plan을 통과하지 못했다.

## 알아둘 점

- 같은 루트에 봇 PR이 여러 개 열리면 `main.tf`나 변수 파일에서 충돌할 수 있다.
  그때는 PR 설명에 있는 변경 이벤트 JSON으로 워크플로를 수동 실행(`workflow_dispatch`)해서 다시 만든다.
- `imports_<change_id>.tf`는 apply한 뒤 지워도 된다.
- state는 `TF_STATE_BUCKET` 버킷 하나에 있다고 가정한다.
