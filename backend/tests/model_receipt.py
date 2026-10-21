import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from llm_gateway.admin_seed import REQUIRED_PROOFS
from llm_gateway.catalog import CatalogModel

ROOT = Path(__file__).resolve().parents[2]


def model_config(directory: Path) -> Path:
    path = directory / "config/models.playground.json"
    if path.is_file():
        return path
    raw = json.loads((ROOT / "config/models.playground.json").read_text())
    raw["model"]["credentialReference"] = (
        "arn:aws:secretsmanager:ap-northeast-1:111122223333:"
        "secret:llm-gateway/providers/gemini-abcdef"
    )
    model = CatalogModel.model_validate(raw["model"])
    raw["modelFingerprint"] = model.fingerprint()
    now = datetime.now(UTC)
    raw["verifiedAt"] = (now - timedelta(minutes=1)).isoformat()
    raw["validUntil"] = (now + timedelta(hours=1)).isoformat()
    raw["sources"] = ["https://example.test/synthetic-model-proof"]
    raw["artifacts"] = {}
    proof = b"synthetic local proof"
    for name in REQUIRED_PROOFS:
        artifact = directory / name
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(proof)
        raw["artifacts"][name] = sha256(proof).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw))
    return path
