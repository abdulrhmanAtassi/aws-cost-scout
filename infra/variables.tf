variable "region" {
  type        = string
  default     = "us-east-1"
  description = "AWS region for all test resources"
}
variable "project_name" {
  type        = string
  default     = "aws-cost-scout"
  description = "Prefix used in resource names"
}
