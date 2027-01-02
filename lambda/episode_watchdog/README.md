# Missing-episode alert

`mikecast-episode-watchdog` is a small Lambda that runs at **7:15 AM ET** every day and emails
(through the `mikecast-alerts` SNS topic) when today's episode isn't live. It reads only S3, so it
also catches runs that never started or were killed, which the `mikecast-errors` log alarm can't see.

It alerts when any of these is true:

- `data/YYYY-MM-DD.json` is missing or isn't valid JSON
- the episode has no audio, or its MP3 is missing or under 500 KB
- `data/feed.xml` doesn't list the episode

If the check itself crashes, the `mikecast-episode-watchdog-errors` alarm emails instead.

```bash
# Create or update everything (Lambda, IAM roles, schedule, alarm); safe to re-run
./deploy.sh

# Check a date by hand; "test": true marks any email as a test
aws lambda invoke --region us-east-1 --function-name mikecast-episode-watchdog \
  --cli-binary-format raw-in-base64-out --payload '{"date":"2027-01-02","test":true}' /dev/stdout
```

Pushing to `main` doesn't deploy this Lambda; run `deploy.sh` after changing `handler.py`.
Tests: `crew/tests/test_episode_watchdog.py`.
