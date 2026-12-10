output "collector_arn" {
  value = aws_lambda_function.collector.arn
}

output "collector_name" {
  value = aws_lambda_function.collector.function_name
}

output "flusher_arn" {
  value = aws_lambda_function.flusher.arn
}

output "flusher_name" {
  value = aws_lambda_function.flusher.function_name
}

output "log_groups" {
  value = {
    collector = aws_cloudwatch_log_group.collector.name
    flusher   = aws_cloudwatch_log_group.flusher.name
  }
}

output "collector_failures_queue" {
  description = "collector가 재시도까지 실패한 이벤트가 남는 SQS 큐"
  value = {
    name = aws_sqs_queue.collector_failures.name
    url  = aws_sqs_queue.collector_failures.url
  }
}
