variable "aws_region" {
  description = "Region whyred calls Bedrock from (the requesting Region of the inference profile)."
  type        = string
  default     = "us-west-2"
}

variable "iam_user_name" {
  description = "IAM user whyred runs as. It can only call the one Claude model below."
  type        = string
  default     = "whyred-agent"
}

variable "inference_profile_id" {
  description = "Bedrock inference profile whyred calls; must match WHYRED_MODEL_ID."
  type        = string
  default     = "global.anthropic.claude-sonnet-5-5"
}

variable "foundation_model_id" {
  description = "Foundation model behind the inference profile, e.g. anthropic.claude-...; look it up with `aws bedrock get-inference-profile` (see terraform.tfvars.example)."
  type        = string

  validation {
    condition     = can(regex("^anthropic\\.", var.foundation_model_id))
    error_message = "foundation_model_id must be the model ID without the 'global.' prefix, starting with 'anthropic.'."
  }
}

variable "monthly_budget_usd" {
  description = "Monthly AWS spend that triggers email alerts. Alerts only; nothing is blocked."
  type        = string
  default     = "10"
}

variable "alert_email" {
  description = "Email address that receives budget alerts. Set it in terraform.tfvars, which is git-ignored."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.alert_email))
    error_message = "alert_email must be a valid email address."
  }
}
