variable "prefix" {}
variable "flusher_name" {}
variable "flusher_log_group" {}
variable "collector_failures_queue_name" {}

variable "alert_email" {
  type    = string
  default = null
}
