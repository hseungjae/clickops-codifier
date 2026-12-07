terraform {
  required_version = ">= 1.5"
  required_providers {
    aws     = { source = "hashicorp/aws", version = ">= 5.0" }
    archive = { source = "hashicorp/archive", version = ">= 2.4" }
  }
}

provider "aws" {
  region = var.region
}

# IAM 같은 글로벌 서비스의 CloudTrail 이벤트는 us-east-1 EventBridge로만 들어온다.
provider "aws" {
  alias  = "us_east_1"
  region = "us-east-1"
}

data "aws_caller_identity" "current" {}

locals {
  name       = "console-to-code"
  account_id = data.aws_caller_identity.current.account_id

  # 콘솔 세션에서 나온 쓰기 API 호출만 (EventBridge에는 원래 쓰기 호출만 들어온다).
  # 1일차에 샌드박스에서 실제 이벤트를 찍어 보고 필드 값이 "true" 문자열인지 확인할 것.
  console_change_pattern = jsonencode({
    "detail-type" = ["AWS API Call via CloudTrail"]
    detail = {
      sessionCredentialFromConsole = ["true"]
    }
  })
}

# ---------------------------------------------------------------------------
# 묶음 저장소: 같은 사람의 연속된 콘솔 변경을 10분 단위로 모은다.

resource "aws_dynamodb_table" "groups" {
  name         = "${local.name}-groups"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "group_key"

  attribute {
    name = "group_key"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

# repository_dispatch를 보낼 GitHub 토큰. 값은 CLI로 넣는다 (README 참고).
resource "aws_secretsmanager_secret" "github_token" {
  name = "${local.name}/github-token"
}

# ---------------------------------------------------------------------------
# Lambda

data "archive_file" "src" {
  type        = "zip"
  source_dir  = "${path.module}/../../src/detector"
  output_path = "${path.module}/.build/src.zip"
  excludes    = ["__pycache__"]
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "lambda" {
  name               = "${local.name}-lambda"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy_attachment" "lambda_logs" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "lambda" {
  statement {
    sid       = "Groups"
    actions   = ["dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Scan"]
    resources = [aws_dynamodb_table.groups.arn]
  }

  statement {
    sid       = "GitHubToken"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.github_token.arn]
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

resource "aws_iam_role_policy" "lambda" {
  name   = "${local.name}-lambda"
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.lambda.json
}

resource "aws_cloudwatch_log_group" "collector" {
  name              = "/aws/lambda/${local.name}-collector"
  retention_in_days = 30
}

resource "aws_cloudwatch_log_group" "flusher" {
  name              = "/aws/lambda/${local.name}-flusher"
  retention_in_days = 30
}

resource "aws_lambda_function" "collector" {
  function_name    = "${local.name}-collector"
  role             = aws_iam_role.lambda.arn
  runtime          = "python3.13"
  handler          = "collector.handler"
  filename         = data.archive_file.src.output_path
  source_code_hash = data.archive_file.src.output_base64sha256
  timeout          = 30

  environment {
    variables = {
      TABLE_NAME          = aws_dynamodb_table.groups.name
      ALLOWED_SCOPES      = join(",", var.allowed_scopes)
      EXCLUDED_PRINCIPALS = join(",", var.excluded_principals)
    }
  }

  depends_on = [aws_cloudwatch_log_group.collector]
}

resource "aws_lambda_function" "flusher" {
  function_name    = "${local.name}-flusher"
  role             = aws_iam_role.lambda.arn
  runtime          = "python3.13"
  handler          = "flusher.handler"
  filename         = data.archive_file.src.output_path
  source_code_hash = data.archive_file.src.output_base64sha256
  timeout          = 120

  environment {
    variables = {
      TABLE_NAME              = aws_dynamodb_table.groups.name
      QUIET_SECONDS           = tostring(var.quiet_seconds)
      STATE_BUCKET            = var.state_bucket
      GITHUB_REPO             = var.github_repo
      GITHUB_TOKEN_SECRET_ARN = aws_secretsmanager_secret.github_token.arn
      IDENTITY_MAP            = jsonencode(var.identity_map)
    }
  }

  depends_on = [aws_cloudwatch_log_group.flusher]
}

# ---------------------------------------------------------------------------
# EventBridge: 메인 리전에서 콘솔 변경 → collector

resource "aws_cloudwatch_event_rule" "console_change" {
  name          = "${local.name}-console-change"
  description   = "Write API calls made from AWS console sessions"
  event_pattern = local.console_change_pattern
}

resource "aws_cloudwatch_event_target" "collector" {
  rule = aws_cloudwatch_event_rule.console_change.name
  arn  = aws_lambda_function.collector.arn
}

resource "aws_lambda_permission" "collector_events" {
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.collector.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.console_change.arn
}

# ---------------------------------------------------------------------------
# EventBridge: us-east-1의 콘솔 변경(IAM 등)을 메인 리전 기본 버스로 전달

data "aws_iam_policy_document" "events_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "forward" {
  count              = var.region == "us-east-1" ? 0 : 1
  name               = "${local.name}-forward-us-east-1"
  assume_role_policy = data.aws_iam_policy_document.events_assume.json
}

resource "aws_iam_role_policy" "forward" {
  count = var.region == "us-east-1" ? 0 : 1
  name  = "put-events-main-region"
  role  = aws_iam_role.forward[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "events:PutEvents"
      Resource = "arn:aws:events:${var.region}:${local.account_id}:event-bus/default"
    }]
  })
}

resource "aws_cloudwatch_event_rule" "console_change_us_east_1" {
  count         = var.region == "us-east-1" ? 0 : 1
  provider      = aws.us_east_1
  name          = "${local.name}-console-change"
  description   = "Forward console write calls (IAM etc.) to ${var.region}"
  event_pattern = local.console_change_pattern
}

resource "aws_cloudwatch_event_target" "forward" {
  count    = var.region == "us-east-1" ? 0 : 1
  provider = aws.us_east_1
  rule     = aws_cloudwatch_event_rule.console_change_us_east_1[0].name
  arn      = "arn:aws:events:${var.region}:${local.account_id}:event-bus/default"
  role_arn = aws_iam_role.forward[0].arn
}

# ---------------------------------------------------------------------------
# 2분마다 flusher 실행

resource "aws_cloudwatch_event_rule" "flush" {
  name                = "${local.name}-flush"
  schedule_expression = "rate(2 minutes)"
}

resource "aws_cloudwatch_event_target" "flusher" {
  rule = aws_cloudwatch_event_rule.flush.name
  arn  = aws_lambda_function.flusher.arn
}

resource "aws_lambda_permission" "flusher_schedule" {
  statement_id  = "AllowSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.flusher.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.flush.arn
}
