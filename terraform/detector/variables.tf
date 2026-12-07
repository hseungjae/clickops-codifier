variable "region" {
  description = "감지기를 둘 메인 리전"
  type        = string
  default     = "ap-northeast-2"
}

variable "state_bucket" {
  description = "tfstate가 들어 있는 S3 버킷. 이미 코드로 관리 중인 리소스인지 판별할 때 읽는다."
  type        = string
}

variable "state_bucket_kms_key_arn" {
  description = "state 버킷이 KMS 키로 암호화돼 있으면 그 키 ARN"
  type        = string
  default     = null
}

variable "github_repo" {
  description = "코드 생성 워크플로가 있는 인프라 레포 (org/repo)"
  type        = string
}

variable "identity_map" {
  description = "세션 이름(SSO 이메일 등) 또는 IAM 사용자 이름 → GitHub·Slack 계정"
  type = map(object({
    github = optional(string)
    slack  = optional(string)
  }))
  default = {}
}

variable "excluded_principals" {
  description = "무시할 주체 ARN 패턴 (fnmatch). 예: 장애 대응용 break-glass 역할"
  type        = list(string)
  default     = []
}

variable "allowed_scopes" {
  description = "처리할 범위. 리전 이름 또는 \"global\"(IAM 등)"
  type        = list(string)
  default     = ["ap-northeast-2", "global"]
}

variable "quiet_seconds" {
  description = "이 시간 동안 같은 사람의 새 콘솔 변경이 없으면 묶음을 보낸다"
  type        = number
  default     = 600
}
