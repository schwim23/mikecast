"""GitHub Actions reaches AWS through OIDC, not a stored access key.

Before 2027-01-02 deploy.yml and special.yml signed in with a long-lived IAM access
key kept in repo secrets, and hardcoded the subnet and security group ids. Both now
assume a role with a short-lived OIDC token and read the network ids from repo
variables.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AWS_WORKFLOWS = [ROOT / ".github/workflows/deploy.yml", ROOT / ".github/workflows/special.yml"]


def test_no_stored_aws_keys_in_workflows():
    for wf in sorted((ROOT / ".github/workflows").glob("*.yml")):
        text = wf.read_text()
        assert "aws-access-key-id" not in text, wf.name
        assert "AWS_SECRET_ACCESS_KEY" not in text, wf.name


def test_aws_workflows_assume_the_deploy_role_with_an_oidc_token():
    for wf in AWS_WORKFLOWS:
        text = wf.read_text()
        assert "role-to-assume: ${{ secrets.AWS_DEPLOY_ROLE_ARN }}" in text, wf.name
        assert "id-token: write" in text, wf.name


def test_network_ids_come_from_repo_variables():
    for wf in AWS_WORKFLOWS:
        text = wf.read_text()
        assert "subnet-0" not in text and "sg-0" not in text, wf.name
        assert "vars.MIKECAST_SUBNET_ID" in text and "vars.MIKECAST_SECURITY_GROUP_ID" in text, wf.name


def test_scheduler_target_expands_the_network_ids():
    # The --target JSON is single-quoted in the shell, so each id must break out of
    # the quotes ('"$VAR"') to expand; a bare "$VAR" would reach AWS literally.
    text = (ROOT / ".github/workflows/deploy.yml").read_text()
    assert '"Subnets": ["\'"$SUBNET_ID"\'"]' in text
    assert '"SecurityGroups": ["\'"$SECURITY_GROUP_ID"\'"]' in text


def test_special_run_expands_the_network_ids():
    # run-task's argument must be double-quoted: inside single quotes AWS would get
    # the literal text "$SUBNET_ID" and every special run would fail.
    text = (ROOT / ".github/workflows/special.yml").read_text()
    assert (
        '--network-configuration "awsvpcConfiguration={subnets=[$SUBNET_ID],'
        'securityGroups=[$SECURITY_GROUP_ID],assignPublicIp=ENABLED}"'
    ) in text
