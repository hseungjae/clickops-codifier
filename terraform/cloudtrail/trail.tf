locals {
  trail_name = "${var.prefix}-trail"
  trail_arn  = "arn:aws:cloudtrail:${var.region}:${var.account_id}:trail/${local.trail_name}"
}

# 관리 이벤트를 모든 리전에서 기록한다. IAM 같은 글로벌 이벤트는 us-east-1에 남는다.
resource "aws_cloudtrail" "main" {
  name                          = local.trail_name
  s3_bucket_name                = aws_s3_bucket.trail.id
  is_multi_region_trail         = true
  include_global_service_events = true

  depends_on = [aws_s3_bucket_policy.trail]
}
