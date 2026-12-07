output "console_change_rule" {
  value = aws_cloudwatch_event_rule.console_change.name
}

output "flush_rule" {
  value = aws_cloudwatch_event_rule.flush.name
}
