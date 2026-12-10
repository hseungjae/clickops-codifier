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
  role             = aws_iam_role.collector.arn
  runtime          = "python3.13"
  handler          = "collector.handler"
  filename         = data.archive_file.detector.output_path
  source_code_hash = data.archive_file.detector.output_base64sha256
  timeout          = 30
  architectures    = ["arm64"] # 순수 Python이라 아키텍처를 타지 않는다. x86보다 GB-초 단가가 20% 싸다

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

  # 새 역할에 권한이 다 붙은 뒤에 옮긴다 (그 전에 옮기면 잠깐 묶음에 쓰지도, 보안 그룹을 읽지도 못한다)
  depends_on = [aws_cloudwatch_log_group.collector, aws_iam_role_policy_attachment.collector_logs, aws_iam_role_policy.collector]
}

# 조용해진 묶음을 꺼내 인프라 레포에 repository_dispatch를 보낸다.
resource "aws_lambda_function" "flusher" {
  function_name    = "${var.prefix}-flusher"
  role             = aws_iam_role.flusher.arn
  runtime          = "python3.13"
  handler          = "flusher.handler"
  filename         = data.archive_file.detector.output_path
  source_code_hash = data.archive_file.detector.output_base64sha256
  timeout          = 120
  architectures    = ["arm64"]
  # tfstate 파싱은 CPU와 메모리를 쓴다. 기본 128MB는 vCPU의 1/14쯤이고, 파싱 중에는 파일 크기의 몇 배를 잡는다.
  # 평소 1분 주기 실행은 Scan 한 번이라 512MB여도 비용은 프리 티어 안이다.
  memory_size = 512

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

  depends_on = [aws_cloudwatch_log_group.flusher, aws_iam_role_policy_attachment.flusher_logs]
}
