terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.4"
    }
    tls = {
      source  = "hashicorp/tls"
      version = "~> 4.0"
    }
  }
}

provider "aws" {
  region  = var.region
  profile = var.awscli_profile

  default_tags {
    tags = { Project = var.prefix }
  }
}

# IAM 같은 글로벌 서비스의 CloudTrail 이벤트는 us-east-1 EventBridge로만 들어온다.
provider "aws" {
  alias   = "us_east_1"
  region  = "us-east-1"
  profile = var.awscli_profile

  default_tags {
    tags = { Project = var.prefix }
  }
}
