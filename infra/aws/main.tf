data "aws_caller_identity" "current" {}

locals {
  inference_profile_arn  = "arn:aws:bedrock:${var.aws_region}:${data.aws_caller_identity.current.account_id}:inference-profile/${var.inference_profile_id}"
  regional_model_arn     = "arn:aws:bedrock:${var.aws_region}::foundation-model/${var.foundation_model_id}"
  global_model_arn       = "arn:aws:bedrock:::foundation-model/${var.foundation_model_id}" # no Region or account: required for global routing
  bedrock_invoke_actions = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
}

resource "aws_iam_user" "whyred" {
  name          = var.iam_user_name
  force_destroy = true # destroy also deletes the access key created outside Terraform
}

# The three statements follow AWS's policy for global cross-Region inference profiles:
# https://docs.aws.amazon.com/bedrock/latest/userguide/global-cross-region-inference.html
data "aws_iam_policy_document" "bedrock_invoke" {
  statement {
    sid       = "InvokeThroughTheInferenceProfile"
    actions   = local.bedrock_invoke_actions
    resources = [local.inference_profile_arn]

    condition {
      test     = "StringEquals"
      variable = "aws:RequestedRegion"
      values   = [var.aws_region]
    }
  }

  statement {
    sid       = "RegionalModelOnlyViaTheProfile"
    actions   = local.bedrock_invoke_actions
    resources = [local.regional_model_arn]

    condition {
      test     = "StringEquals"
      variable = "aws:RequestedRegion"
      values   = [var.aws_region]
    }
    condition {
      test     = "StringEquals"
      variable = "bedrock:InferenceProfileArn"
      values   = [local.inference_profile_arn]
    }
  }

  statement {
    sid       = "GlobalModelOnlyViaTheProfile"
    actions   = local.bedrock_invoke_actions
    resources = [local.global_model_arn]

    condition {
      test     = "StringEquals"
      variable = "aws:RequestedRegion"
      values   = ["unspecified"]
    }
    condition {
      test     = "StringEquals"
      variable = "bedrock:InferenceProfileArn"
      values   = [local.inference_profile_arn]
    }
  }
}

resource "aws_iam_user_policy" "bedrock_invoke" {
  name   = "whyred-bedrock-invoke"
  user   = aws_iam_user.whyred.name
  policy = data.aws_iam_policy_document.bedrock_invoke.json
}

# The access key is created with the AWS CLI, not here, so its secret never lands in terraform.tfstate.

resource "aws_budgets_budget" "monthly" {
  name         = "whyred-monthly"
  budget_type  = "COST"
  limit_amount = var.monthly_budget_usd
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 50
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.alert_email]
  }
}
