# 묶음 저장소: 같은 사람의 연속된 콘솔 변경을 모아 둔다. 보낸 묶음은 지우고, 남은 것도 TTL로 지워진다.
resource "aws_dynamodb_table" "groups" {
  name         = "${var.prefix}-groups"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "group_key"

  attribute {
    name = "group_key"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}
