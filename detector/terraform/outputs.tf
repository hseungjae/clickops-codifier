output "github_token_secret_arn" {
  description = "여기에 GitHub 토큰 값을 넣어야 flusher가 동작한다"
  value       = aws_secretsmanager_secret.github_token.arn
}

output "groups_table" {
  value = aws_dynamodb_table.groups.name
}

output "log_groups" {
  description = "지원하지 않는 콘솔 변경은 collector 로그에 unsupported로 남는다"
  value = {
    collector = aws_cloudwatch_log_group.collector.name
    flusher   = aws_cloudwatch_log_group.flusher.name
  }
}
