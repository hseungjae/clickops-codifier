# cloudtrail 모듈: 계정에 트레일이 없을 때만 만든다 (create_cloudtrail)
module "cloudtrail" {
  source     = "./cloudtrail"
  count      = var.create_cloudtrail ? 1 : 0
  prefix     = var.prefix
  region     = var.region
  account_id = data.aws_caller_identity.current.account_id
}

module "dynamodb" {
  source = "./dynamodb"
  prefix = var.prefix
}

module "secretsmanager" {
  source = "./secretsmanager"
  prefix = var.prefix
}

# lambda 모듈: collector, flusher 함수와 실행 역할 (호출 권한은 eventbridge 모듈에서 처리)
module "lambda" {
  source                   = "./lambda"
  prefix                   = var.prefix
  source_dir               = "${path.root}/../src/detector"
  table_name               = module.dynamodb.table_name
  table_arn                = module.dynamodb.table_arn
  github_token_secret_arn  = module.secretsmanager.github_token_secret_arn
  github_repo              = var.github_repo
  state_bucket             = var.state_bucket
  state_bucket_kms_key_arn = var.state_bucket_kms_key_arn
  identity_map             = var.identity_map
  excluded_principals      = var.excluded_principals
  watch_name_prefixes      = var.watch_name_prefixes
  watch_unknown_events     = var.watch_unknown_events
  ignored_events           = var.ignored_events
  allowed_scopes           = var.allowed_scopes
  quiet_seconds            = var.quiet_seconds
}

# eventbridge 모듈: 콘솔 변경 → collector, us-east-1 → 메인 리전 전달, 1분마다 flusher
module "eventbridge" {
  source = "./eventbridge"
  providers = {
    aws           = aws
    aws.us_east_1 = aws.us_east_1
  }
  prefix         = var.prefix
  region         = var.region
  account_id     = data.aws_caller_identity.current.account_id
  collector_arn  = module.lambda.collector_arn
  collector_name = module.lambda.collector_name
  flusher_arn    = module.lambda.flusher_arn
  flusher_name   = module.lambda.flusher_name
}

# monitoring 모듈: 콘솔 변경이 PR로 이어지지 못했을 때 알람 → SNS (alert_email이 있으면 메일)
module "monitoring" {
  source                        = "./monitoring"
  prefix                        = var.prefix
  flusher_name                  = module.lambda.flusher_name
  flusher_log_group             = module.lambda.log_groups.flusher
  collector_failures_queue_name = module.lambda.collector_failures_queue.name
  alert_email                   = var.alert_email
}

# iam 모듈: GitHub Actions가 plan을 돌릴 읽기 전용 역할 (+ 필요하면 OIDC 공급자)
module "iam" {
  source                = "./iam"
  prefix                = var.prefix
  github_repo           = var.github_repo
  github_branch         = var.github_branch
  github_repo_immutable = var.github_repo_immutable
  create_oidc_provider  = var.create_github_oidc_provider
}
