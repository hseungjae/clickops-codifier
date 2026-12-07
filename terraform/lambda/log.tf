# Lambda보다 먼저 만들어야 보관 기간이 적용된다.
resource "aws_cloudwatch_log_group" "collector" {
  name              = "/aws/lambda/${var.prefix}-collector"
  retention_in_days = 30
}

resource "aws_cloudwatch_log_group" "flusher" {
  name              = "/aws/lambda/${var.prefix}-flusher"
  retention_in_days = 30
}
