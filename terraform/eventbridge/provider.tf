# us-east-1 전달 규칙에 쓸 provider를 루트에서 받는다.
terraform {
  required_providers {
    aws = {
      source                = "hashicorp/aws"
      configuration_aliases = [aws.us_east_1]
    }
  }
}
