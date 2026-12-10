data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# --- collector: 콘솔 사용자의 이벤트를 받는다. 묶음에 쓰는 것 말고는 아무것도 읽지 못하게 둔다 ---

resource "aws_iam_role" "collector" {
  name               = "${var.prefix}-collector"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_iam_role_policy_attachment" "collector_logs" {
  role       = aws_iam_role.collector.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "collector" {
  statement {
    sid       = "Groups"
    actions   = ["dynamodb:UpdateItem"]
    resources = [var.table_arn]
  }

  statement {
    # 보안 그룹 규칙은 이름이 없어서 prefix 비교에 부모 보안 그룹 이름을 쓴다
    sid       = "SecurityGroupName"
    actions   = ["ec2:DescribeSecurityGroups"]
    resources = ["*"]
  }

  statement {
    # 재시도까지 실패한 이벤트를 실패 큐에 남긴다 (event_invoke_config의 on_failure)
    sid       = "FailureQueue"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.collector_failures.arn]
  }
}

resource "aws_iam_role_policy" "collector" {
  name   = "${var.prefix}-collector"
  role   = aws_iam_role.collector.id
  policy = data.aws_iam_policy_document.collector.json
}

# --- flusher: 묶음을 꺼내 tfstate와 비교하고 GitHub로 보낸다 ---
# 역할 이름은 예전 공용 역할 이름(<prefix>-lambda)을 그대로 쓴다. 다른 계정의 state 버킷 정책이 이 이름을 허용하고 있다.

resource "aws_iam_role" "flusher" {
  name               = "${var.prefix}-lambda"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_iam_role_policy_attachment" "flusher_logs" {
  role       = aws_iam_role.flusher.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "flusher" {
  statement {
    # Scan으로 찾고, 조건부 삭제로 꺼내고, 실패하면 UpdateItem으로 되돌린다
    sid       = "Groups"
    actions   = ["dynamodb:Scan", "dynamodb:DeleteItem", "dynamodb:UpdateItem"]
    resources = [var.table_arn]
  }

  statement {
    sid       = "GitHubToken"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [var.github_token_secret_arn]
  }

  statement {
    sid       = "StateList"
    actions   = ["s3:ListBucket"]
    resources = ["arn:aws:s3:::${var.state_bucket}"]
  }

  statement {
    sid       = "StateRead"
    actions   = ["s3:GetObject"]
    resources = ["arn:aws:s3:::${var.state_bucket}/*"]
  }

  dynamic "statement" {
    for_each = var.state_bucket_kms_key_arn == null ? [] : [var.state_bucket_kms_key_arn]
    content {
      sid       = "StateDecrypt"
      actions   = ["kms:Decrypt"]
      resources = [statement.value]
    }
  }
}

resource "aws_iam_role_policy" "flusher" {
  name   = "${var.prefix}-lambda"
  role   = aws_iam_role.flusher.id
  policy = data.aws_iam_policy_document.flusher.json

  # 예전에는 collector도 이 역할을 썼다. collector가 새 역할로 옮긴 뒤에 이 역할에서 collector 권한을 뺀다.
  depends_on = [aws_lambda_function.collector]
}

# 예전에는 두 함수가 역할 하나(aws_iam_role.lambda)를 같이 썼다. 그 역할은 flusher 것으로 남긴다.
moved {
  from = aws_iam_role.lambda
  to   = aws_iam_role.flusher
}

moved {
  from = aws_iam_role_policy_attachment.logs
  to   = aws_iam_role_policy_attachment.flusher_logs
}

moved {
  from = aws_iam_role_policy.lambda
  to   = aws_iam_role_policy.flusher
}
