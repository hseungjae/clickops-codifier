variable "region" {
  description = "감지기를 둘 메인 리전"
  default     = "ap-northeast-2"
}

variable "awscli_profile" {
  description = "AWS CLI 프로필. 비우면 AWS_PROFILE 환경 변수나 기본 자격 증명을 쓴다"
  type        = string
  default     = null
}

variable "prefix" {
  description = "리소스 이름 앞에 붙는다. 바꾸면 워크플로의 역할 이름(console-to-code-readonly)도 같이 바꿔야 한다"
  default     = "console-to-code"
}

variable "state_bucket" {
  description = "인프라 tfstate가 들어 있는 S3 버킷. 이미 코드로 관리 중인 리소스인지 판별할 때 읽는다"
  type        = string
}

variable "state_bucket_kms_key_arn" {
  description = "state 버킷이 KMS 키로 암호화돼 있으면 그 키 ARN"
  type        = string
  default     = null
}

variable "github_repo" {
  description = "PR을 만들 인프라 레포 (org/repo)"
  type        = string
}

variable "github_repo_immutable" {
  description = "레포가 OIDC immutable subject를 쓰면 그 형식의 이름 (owner@ID/repo@ID). gh api repos/<레포>/actions/oidc/customization/sub 의 sub_claim_prefix에서 repo: 뒤 부분"
  type        = string
  default     = null
}

variable "github_branch" {
  description = "인프라 레포의 기본 브랜치. repository_dispatch는 이 브랜치에서 돈다"
  default     = "main"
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

variable "watch_name_prefixes" {
  description = "이 prefix로 시작하는 이름의 리소스만 코드로 옮긴다. 비우면 전부. 이름이 없는 리소스는 가리키는 부모의 이름으로 본다"
  type        = list(string)
  default     = []
}

variable "watch_unknown_events" {
  description = "true면 mapping.py의 HANDLERS에 없는 생성 이벤트도 보내고, 코드 생성기에서 Claude가 타입과 import ID를 추론한다. false면 HANDLERS에 있는 이벤트만 처리한다"
  type        = bool
  default     = true
}

variable "ignored_events" {
  description = "무시할 생성 이벤트. \"EventName\" 또는 \"서비스:EventName\" 형식이고 와일드카드(*)를 쓸 수 있다. 예: \"ec2:CreateDefaultVpc\""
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
  default     = 60
}

variable "create_github_oidc_provider" {
  description = "계정에 GitHub OIDC 공급자가 없으면 true. 계정에 하나만 있을 수 있고, destroy하면 같이 지워진다"
  type        = bool
  default     = false
}

variable "create_cloudtrail" {
  description = "계정에 CloudTrail 트레일이 없으면 true. 트레일이 있어야 EventBridge로 API 호출 이벤트가 온다"
  type        = bool
  default     = false
}

variable "alert_email" {
  description = "알람을 받을 이메일. 설정하지 않거나 빈 문자열이면 알람은 만들지만 SNS 구독은 만들지 않는다 (나중에 토픽에 직접 구독을 붙여도 된다)"
  type        = string
  default     = null
}
