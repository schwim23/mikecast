#!/usr/bin/env bash
# Create or update the missing-episode alert: Lambda, its two IAM roles, the 7:15 AM ET
# schedule, and an alarm for when the check itself fails. Safe to re-run.
set -euo pipefail

export AWS_REGION="${AWS_REGION:-us-east-1}" AWS_PAGER=""
FN=mikecast-episode-watchdog
BUCKET="${S3_BUCKET:-mikecast-io-data}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
TOPIC="arn:aws:sns:$AWS_REGION:$ACCOUNT:mikecast-alerts"
FN_ARN="arn:aws:lambda:$AWS_REGION:$ACCOUNT:function:$FN"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

trust() { printf '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"%s"},"Action":"sts:AssumeRole"}]}' "$1"; }
role() {  # name, service, inline policy JSON
  aws iam get-role --role-name "$1" >/dev/null 2>&1 || {
    aws iam create-role --role-name "$1" --assume-role-policy-document "$(trust "$2")" >/dev/null
    NEW_ROLE=1
  }
  aws iam put-role-policy --role-name "$1" --policy-name "$1" --policy-document "$3"
}

NEW_ROLE=0
role "$FN-role" lambda.amazonaws.com "$(cat <<JSON
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":"s3:GetObject","Resource":"arn:aws:s3:::$BUCKET/data/*"},
 {"Effect":"Allow","Action":"s3:ListBucket","Resource":"arn:aws:s3:::$BUCKET","Condition":{"StringLike":{"s3:prefix":"data/*"}}},
 {"Effect":"Allow","Action":"sns:Publish","Resource":"$TOPIC"},
 {"Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents"],"Resource":"arn:aws:logs:$AWS_REGION:$ACCOUNT:log-group:/aws/lambda/$FN*"}]}
JSON
)"
role "$FN-scheduler" scheduler.amazonaws.com \
  "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"lambda:InvokeFunction\",\"Resource\":\"$FN_ARN\"}]}"
[ "$NEW_ROLE" = 0 ] || sleep 12   # new roles take a few seconds to become usable

python3 - "$HERE/handler.py" "$TMP/function.zip" <<'PY'
import sys, zipfile
with zipfile.ZipFile(sys.argv[2], "w", zipfile.ZIP_DEFLATED) as z:
    z.write(sys.argv[1], "handler.py")
PY
ENVIRONMENT="Variables={S3_BUCKET=$BUCKET,ALERT_TOPIC_ARN=$TOPIC}"
if aws lambda get-function --function-name "$FN" >/dev/null 2>&1; then
  aws lambda update-function-code --function-name "$FN" --zip-file "fileb://$TMP/function.zip" >/dev/null
  aws lambda wait function-updated --function-name "$FN"
  aws lambda update-function-configuration --function-name "$FN" --environment "$ENVIRONMENT" >/dev/null
  aws lambda wait function-updated --function-name "$FN"
else
  aws lambda create-function --function-name "$FN" --runtime python3.12 --handler handler.handler \
    --timeout 30 --memory-size 256 --role "arn:aws:iam::$ACCOUNT:role/$FN-role" \
    --environment "$ENVIRONMENT" --zip-file "fileb://$TMP/function.zip" >/dev/null
  aws lambda wait function-active --function-name "$FN"
fi

VERB=create-schedule
aws scheduler get-schedule --name "$FN" >/dev/null 2>&1 && VERB=update-schedule
aws scheduler "$VERB" --name "$FN" \
  --schedule-expression "cron(15 7 * * ? *)" --schedule-expression-timezone America/New_York \
  --flexible-time-window Mode=OFF \
  --target "{\"Arn\":\"$FN_ARN\",\"RoleArn\":\"arn:aws:iam::$ACCOUNT:role/$FN-scheduler\",\"Input\":\"{}\"}" >/dev/null

# If the check itself crashes, that emails too.
aws cloudwatch put-metric-alarm --alarm-name "$FN-errors" --namespace AWS/Lambda --metric-name Errors \
  --dimensions "Name=FunctionName,Value=$FN" --statistic Sum --period 300 --evaluation-periods 1 \
  --threshold 1 --comparison-operator GreaterThanOrEqualToThreshold --treat-missing-data notBreaching \
  --alarm-actions "$TOPIC"
echo "Deployed $FN: daily at 7:15 AM ET."
