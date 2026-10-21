"""The actual CLI records failed localhost dispatches without exposing content."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.integration.test_cloud_runner_http import Wire
from tests.integration.test_cloud_runner_http import wire as wire  # noqa: PLC0414 - pytest fixture export
from tests.model_receipt import model_config

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("mode", ["redirect", "disconnect", "missing-id", "failure"])
def test_cli_failure_preserves_dispatch_reservation_and_fresh_receipt(
    wire: Wire, tmp_path: Path, mode: str
) -> None:
    # Given: real CLI/guard/HTTP with cloud preflight replaced by an explicit fixture.
    wire.mode = mode
    model_config(tmp_path / "seed")
    script = tmp_path / "fixture.py"
    script.write_text("""
import sys
from datetime import UTC, datetime
from pathlib import Path
import boto3
sys.path.insert(0, sys.argv[1])
from qa import run_cloud, cloud_scenarios
from qa.cloud_deployment import Deployment, Receipt
from qa.paid_guard import initialize
from scripts.deploy import Manifest
root, url, evidence = sys.argv[1:]
cloud_scenarios.CONFIG = Path(evidence) / 'seed/config/models.playground.json'
run_cloud.CONFIG = cloud_scenarios.CONFIG
cloud_scenarios.JOURNAL = Path(evidence) / 'fixture-journal'
initialize(cloud_scenarios.JOURNAL)
manifest = Manifest(created_at=datetime.now(UTC), account='111122223333',
 region='ap-northeast-1', base_version='1', sources={}, artifacts={},
 assembly='/fixture', web_dist='/fixture', microvm_zip='/fixture',
 microvm_sha256='a'*64, image_id='sha256:'+'a'*64, image_tag='fixture',
 preflight='/fixture', diff_review='/fixture')
uri = '111122223333.dkr.ecr.ap-northeast-1.amazonaws.com/fixture@sha256:'+'a'*64
receipt = Receipt(imageUri=uri,
 compute={'GatewayUrl': url}, web={}, invalidation={}, sourceHashes={})
deployment = Deployment(receipt=receipt, manifest=manifest,
 identity={}, data={'LedgerTableName':'fixture'})
run_cloud.run = lambda scenario, path: deployment
run_cloud.hidden_input = lambda prompt: 'sk-gw-'+'a'*43
session = boto3.Session(region_name='ap-northeast-1',
 aws_access_key_id='fixture', aws_secret_access_key='fixture')
cloud_scenarios.boto3.Session = lambda **kwargs: session
sys.argv = ['qa/run_cloud.py', '--scenario', 'gemini-smoke',
 '--execute-paid', '--evidence', evidence]
raise SystemExit(run_cloud.main())
""")
    (tmp_path / "manifest.json").write_text(
        '{"status":"success","cloud_verified":true}'
    )
    # When
    result = subprocess.run(  # noqa: S603 - fixed interpreter and local fixture
        [sys.executable, str(script), str(ROOT), wire.url, str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    # Then: redirection and transport errors are one dispatch, permanently reserved.
    assert result.returncode == 2
    metadata = json.loads(result.stdout)
    assert metadata["status"] == "rejected"
    assert metadata["cloud_verified"] is False
    assert metadata["invocations"] == 1
    assert len(metadata["calls"]) == 1
    assert json.loads((tmp_path / "manifest.json").read_text()) == metadata
    records = (tmp_path / "fixture-journal/reservations.jsonl").read_text().splitlines()
    assert len(records) == 1
    assert json.loads(records[0])["total"] == 568536
    assert wire.requests == ["/v1/chat/completions"]
    assert "private-sentinel" not in result.stdout + result.stderr
