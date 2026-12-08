# GitHub Actions가 plan을 돌릴 읽기 전용 역할.
# 인프라 레포의 기본 브랜치에서 도는 워크플로만 쓸 수 있다 (PR 브랜치는 못 씀).
data "aws_iam_policy_document" "trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [local.oidc_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      # immutable subject를 켠 레포는 sub가 repo:owner@ID/repo@ID:... 형식이라 둘 다 받는다.
      values = compact([
        "repo:${var.github_repo}:ref:refs/heads/${var.github_branch}",
        var.github_repo_immutable == null ? "" : "repo:${var.github_repo_immutable}:ref:refs/heads/${var.github_branch}",
      ])
    }
  }
}

# 워크플로가 이 이름(console-to-code-readonly)으로 역할 ARN을 만든다.
resource "aws_iam_role" "readonly" {
  name                 = "${var.prefix}-readonly"
  assume_role_policy   = data.aws_iam_policy_document.trust.json
  max_session_duration = 3600
}

# 1단계는 넓게 시작한다. ReadOnlyAccess는 S3 객체 읽기까지 포함하므로,
# 지원 리소스 타입이 정해지면 plan에 필요한 Describe/Get/List 권한으로 좁힐 것.
resource "aws_iam_role_policy_attachment" "readonly" {
  role       = aws_iam_role.readonly.name
  policy_arn = "arn:aws:iam::aws:policy/ReadOnlyAccess"
}
