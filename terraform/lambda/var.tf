variable "prefix" {}
variable "source_dir" {}
variable "table_name" {}
variable "table_arn" {}
variable "github_token_secret_arn" {}
variable "github_repo" {}
variable "state_bucket" {}

variable "state_bucket_kms_key_arn" {
  type    = string
  default = null
}

variable "identity_map" {
  type = map(object({
    github = optional(string)
    slack  = optional(string)
  }))
}

variable "excluded_principals" {
  type = list(string)
}

variable "watch_name_prefixes" {
  type = list(string)
}

variable "watch_unknown_events" {
  type = bool
}

variable "ignored_events" {
  type = list(string)
}

variable "allowed_scopes" {
  type = list(string)
}

variable "quiet_seconds" {
  type = number
}
