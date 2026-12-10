# 콘솔 변경이 PR로 이어지지 못한 경우를 알린다. 셋 다 평소에는 0이다.

# flusher가 묶음을 보내지 못함 (재시도 예정이든 포기했든). 토큰 만료·레포 권한·GitHub 장애가 여기로 온다.
# 포기한 묶음은 로그의 flush_failed.change를 인프라 레포 워크플로의 change_json으로 넣어 다시 돌린다.
# (크기 때문에 포기한 변경은 입력 한도를 넘으므로 나눠 넣는다)
resource "aws_cloudwatch_log_metric_filter" "flush_failed" {
  name           = "${var.prefix}-flush-failed"
  log_group_name = var.flusher_log_group
  pattern        = "\"flush_failed\""

  metric_transformation {
    name          = "FlushFailed"
    namespace     = var.prefix
    value         = "1"
    default_value = "0"
  }
}

resource "aws_cloudwatch_metric_alarm" "flush_failed" {
  alarm_name          = "${var.prefix}-flush-failed"
  alarm_description   = "flusher가 변경 묶음을 GitHub로 보내지 못했다. flusher 로그에서 flush_failed를 찾는다."
  namespace           = var.prefix
  metric_name         = aws_cloudwatch_log_metric_filter.flush_failed.metric_transformation[0].name
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

# flusher 실행 자체가 실패함 (묶음을 되돌리지도 못한 경우 포함)
resource "aws_cloudwatch_metric_alarm" "flusher_errors" {
  alarm_name          = "${var.prefix}-flusher-errors"
  alarm_description   = "flusher Lambda 실행이 실패했다. flusher 로그를 본다."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = var.flusher_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

# collector가 재시도까지 실패해 콘솔 이벤트를 묶음에 넣지 못함. 이벤트 원본은 실패 큐에 있다.
# 큐에 남은 수가 아니라 새로 들어온 수를 본다. 남은 수로 보면 큐를 비울 때까지 ALARM에 머물러 다음 실패를 알리지 못한다.
resource "aws_cloudwatch_metric_alarm" "collector_failures" {
  alarm_name          = "${var.prefix}-collector-failures"
  alarm_description   = "collector가 처리하지 못한 콘솔 이벤트가 실패 큐에 새로 들어왔다."
  namespace           = "AWS/SQS"
  metric_name         = "NumberOfMessagesSent"
  dimensions          = { QueueName = var.collector_failures_queue_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}
