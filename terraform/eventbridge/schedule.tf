# 2분마다 flusher 실행
resource "aws_cloudwatch_event_rule" "flush" {
  name                = "${var.prefix}-flush"
  schedule_expression = "rate(2 minutes)"
}

resource "aws_cloudwatch_event_target" "flusher" {
  rule = aws_cloudwatch_event_rule.flush.name
  arn  = var.flusher_arn
}

resource "aws_lambda_permission" "flusher" {
  statement_id  = "AllowSchedule"
  action        = "lambda:InvokeFunction"
  function_name = var.flusher_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.flush.arn
}
