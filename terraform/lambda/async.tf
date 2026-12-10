# EventBridge가 두 함수를 비동기로 부른다. 실패했을 때 어떻게 할지 정한다.

# collector가 재시도(기본 2회)까지 실패한 이벤트를 남겨 두는 큐. 알람이 걸려 있고, 14일 동안 남는다.
resource "aws_sqs_queue" "collector_failures" {
  name                      = "${var.prefix}-collector-failures"
  message_retention_seconds = 14 * 24 * 3600
  sqs_managed_sse_enabled   = true
}

resource "aws_lambda_function_event_invoke_config" "collector" {
  function_name = aws_lambda_function.collector.function_name

  destination_config {
    on_failure {
      destination = aws_sqs_queue.collector_failures.arn
    }
  }

  depends_on = [aws_iam_role_policy.collector]
}

# flusher는 1분마다 돈다. 실패한 실행을 다시 돌리는 대신 다음 주기가 남은 묶음을 꺼낸다.
# (재시도가 다음 주기와 겹치면 같은 시점에 두 실행이 돈다)
resource "aws_lambda_function_event_invoke_config" "flusher" {
  function_name          = aws_lambda_function.flusher.function_name
  maximum_retry_attempts = 0
}
