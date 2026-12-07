output "role_arn" {
  value = aws_iam_role.readonly.arn
}

output "oidc_provider_arn" {
  value = local.oidc_provider_arn
}
