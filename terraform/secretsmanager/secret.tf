# repository_dispatch를 보낼 GitHub 토큰. 값은 state에 남지 않게 CLI로 넣는다 (terraform/README.md).
# destroy 후 바로 다시 만들 수 있게 복구 대기 기간 없이 지운다.
resource "aws_secretsmanager_secret" "github_token" {
  name                    = "${var.prefix}/github-token"
  recovery_window_in_days = 0
}
