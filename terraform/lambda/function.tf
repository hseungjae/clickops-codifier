# src/detector/를 통째로 묶는다. 코드를 고치고 apply하면 두 함수가 같이 갱신된다.
data "archive_file" "detector" {
  type        = "zip"
  source_dir  = var.source_dir
  output_path = "${path.root}/.build/detector.zip"
  excludes    = ["__pycache__"]
}

# 콘솔 변경 이벤트를 받아 DynamoDB에 사람별로 묶는다.
resource "aws_lambda_function" "collector" {
  function_name    = "${var.prefix}-collector"
  role             = aws_iam_role.lambda.arn
  runtime          = "python3.13"
  handler          = "collector.handler"
  filename         = data.archive_file.detector.output_path
  source_code_hash = data.archive_file.detector.output_base64sha256
  timeout          = 30

  environment {
    variables = {
      TABLE_NAME           = var.table_name
      ALLOWED_SCOPES       = join(",", var.allowed_scopes)
      EXCLUDED_PRINCIPALS  = join(",", var.excluded_principals)
      WATCH_NAME_PREFIXES  = join(",", var.watch_name_prefixes)
      WATCH_UNKNOWN_EVENTS = tostring(var.watch_unknown_events)
      IGNORED_EVENTS       = join(",", var.ignored_events)
    }
  }

  depends_on = [aws_cloudwatch_log_group.collector, aws_iam_role_policy_attachment.logs]
}

# 조용해진 묶음을 꺼내 인프라 레포에 repository_dispatch를 보낸다.
resource "aws_lambda_function" "flusher" {
  function_name    = "${var.prefix}-flusher"
  role             = aws_iam_role.lambda.arn
  runtime          = "python3.13"
  handler          = "flusher.handler"
  filename         = data.archive_file.detector.output_path
  source_code_hash = data.archive_file.detector.output_base64sha256
  timeout          = 120

  environment {
    variables = {
      TABLE_NAME              = var.table_name
      QUIET_SECONDS           = tostring(var.quiet_seconds)
      STATE_BUCKET            = var.state_bucket
      GITHUB_REPO             = var.github_repo
      GITHUB_TOKEN_SECRET_ARN = var.github_token_secret_arn
      IDENTITY_MAP            = jsonencode(var.identity_map)
      # 이름 없는 이벤트(CreateRoute 등)가 prefix 리소스를 가리키는지 볼 때 쓴다
      WATCH_NAME_PREFIXES = join(",", var.watch_name_prefixes)
    }
  }

  depends_on = [aws_cloudwatch_log_group.flusher, aws_iam_role_policy_attachment.logs]
}
