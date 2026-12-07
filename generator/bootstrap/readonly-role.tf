# 대상 계정마다 한 번 적용: GitHub Actions가 plan만 돌릴 읽기 전용 역할.
# 계정에 GitHub OIDC 공급자(token.actions.githubusercontent.com)가 이미 있다고 가정한다.

terraform {
  required_version = ">= 1.5"
  required_providers {
    aws = { source = "hashicorp/aws", version = ">= 5.0" }
  }
}

variable "github_repo" {
  description = "워크플로가 있는 인프라 레포 (org/repo)"
  type        = string
}

variable "branch" {
  description = "repository_dispatch는 기본 브랜치에서 돈다"
  type        = string
  default     = "main"
}

data "aws_iam_openid_connect_provider" "github" {
  url = "https://token.actions.githubusercontent.com"
}

data "aws_iam_policy_document" "trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [data.aws_iam_openid_connect_provider.github.arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${var.github_repo}:ref:refs/heads/${var.branch}"]
    }
  }
}

resource "aws_iam_role" "console_to_code" {
  name                 = "console-to-code-readonly"
  assume_role_policy   = data.aws_iam_policy_document.trust.json
  max_session_duration = 3600
}

# 1단계는 넓게 시작한다. ReadOnlyAccess는 S3 객체 읽기까지 포함하므로,
# 지원 리소스 타입이 정해지면 plan에 필요한 Describe/Get/List 권한으로 좁힐 것.
resource "aws_iam_role_policy_attachment" "readonly" {
  role       = aws_iam_role.console_to_code.name
  policy_arn = "arn:aws:iam::aws:policy/ReadOnlyAccess"
}

output "role_arn" {
  value = aws_iam_role.console_to_code.arn
}
