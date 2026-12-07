output "github_token_secret_arn" {
  description = "여기에 GitHub 토큰 값을 넣어야 flusher가 동작한다"
  value       = module.secretsmanager.github_token_secret_arn
}

output "readonly_role_arn" {
  value = module.iam.role_arn
}

output "groups_table" {
  value = module.dynamodb.table_name
}

output "log_groups" {
  description = "지원하지 않는 콘솔 변경은 collector 로그에 unsupported로 남는다"
  value       = module.lambda.log_groups
}

output "cloudtrail_bucket" {
  value = one(module.cloudtrail[*].bucket_name)
}
