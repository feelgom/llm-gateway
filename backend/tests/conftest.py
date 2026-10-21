import os
from collections.abc import Iterator

import pytest

# Fix the target before test collection imports operator modules or spawns CLIs.
os.environ.update(
    {
        "AWS_PROFILE": "gateway-test",
        "AWS_REGION": "ap-northeast-1",
        "GATEWAY_ACCOUNT": "111122223333",
        "GATEWAY_CALLBACK_URL": "https://gateway.example.test/callback",
        "GATEWAY_ARTIFACTS_BUCKET": "gateway-test-artifacts",
        "GATEWAY_GEMINI_SECRET_ARN": (
            "arn:aws:secretsmanager:ap-northeast-1:111122223333:"
            "secret:llm-gateway/providers/gemini-abcdef"
        ),
        "GATEWAY_OWNER_EMAIL": "owner@example.invalid",
        "GATEWAY_DSQL_ENDPOINT": "",
        "GATEWAY_READER_ROLE_ARN": "",
        "GATEWAY_WORKER_ROLE_ARN": "",
    }
)


@pytest.fixture(scope="session", autouse=True)
def isolated_aws_configuration(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    directory = tmp_path_factory.mktemp("aws-config")
    config = directory / "config"
    config.write_text("[profile gateway-test]\nregion=ap-northeast-1\n")
    credentials = directory / "credentials"
    credentials.write_text("")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("AWS_CONFIG_FILE", str(config))
        patch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
        patch.setenv("AWS_EC2_METADATA_DISABLED", "true")
        yield
