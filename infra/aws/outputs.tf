output "iam_user_name" {
  description = "IAM user whyred runs as."
  value       = aws_iam_user.whyred.name
}

output "inference_profile_arn" {
  description = "The only inference profile the user may call."
  value       = local.inference_profile_arn
}

output "budget_name" {
  description = "Budget that emails alert_email."
  value       = aws_budgets_budget.monthly.name
}

output "next_step" {
  description = "Create the access key outside Terraform, so it never enters the state file."
  value       = "aws iam create-access-key --user-name ${aws_iam_user.whyred.name}"
}
