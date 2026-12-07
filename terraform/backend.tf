# state를 S3에 둬서 둘 다 같은 state를 쓴다. 버킷 정보는 backend.hcl에 적는다 (backend.hcl.example 참고).
#   terraform init -backend-config=backend.hcl
terraform {
  backend "s3" {}
}
