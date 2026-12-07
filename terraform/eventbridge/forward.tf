# us-east-1의 콘솔 변경(IAM 등)을 메인 리전 기본 버스로 전달한다. 메인 리전이 us-east-1이면 필요 없다.
locals {
  forward    = var.region != "us-east-1"
  target_bus = "arn:aws:events:${var.region}:${var.account_id}:event-bus/default"
}

data "aws_iam_policy_document" "events_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "forward" {
  count              = local.forward ? 1 : 0
  name               = "${var.prefix}-forward-us-east-1"
  assume_role_policy = data.aws_iam_policy_document.events_assume.json
}

resource "aws_iam_role_policy" "forward" {
  count = local.forward ? 1 : 0
  name  = "put-events-main-region"
  role  = aws_iam_role.forward[0].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "events:PutEvents"
      Resource = local.target_bus
    }]
  })
}

resource "aws_cloudwatch_event_rule" "console_change_us_east_1" {
  count         = local.forward ? 1 : 0
  provider      = aws.us_east_1
  name          = "${var.prefix}-console-change"
  description   = "Forward console write calls (IAM etc.) to ${var.region}"
  event_pattern = local.console_change_pattern
}

resource "aws_cloudwatch_event_target" "forward" {
  count    = local.forward ? 1 : 0
  provider = aws.us_east_1
  rule     = aws_cloudwatch_event_rule.console_change_us_east_1[0].name
  arn      = local.target_bus
  role_arn = aws_iam_role.forward[0].arn
}
