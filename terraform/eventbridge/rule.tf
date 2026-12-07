locals {
  # 콘솔 세션에서 나온 쓰기 API 호출만 (EventBridge에는 원래 쓰기 호출만 들어온다).
  # 1일차에 샌드박스에서 실제 이벤트를 찍어 보고 필드 값이 "true" 문자열인지 확인할 것.
  console_change_pattern = jsonencode({
    "detail-type" = ["AWS API Call via CloudTrail"]
    detail = {
      sessionCredentialFromConsole = ["true"]
    }
  })
}

# 메인 리전의 콘솔 변경 → collector
resource "aws_cloudwatch_event_rule" "console_change" {
  name          = "${var.prefix}-console-change"
  description   = "Write API calls made from AWS console sessions"
  event_pattern = local.console_change_pattern
}

resource "aws_cloudwatch_event_target" "collector" {
  rule = aws_cloudwatch_event_rule.console_change.name
  arn  = var.collector_arn
}

resource "aws_lambda_permission" "collector" {
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = var.collector_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.console_change.arn
}
