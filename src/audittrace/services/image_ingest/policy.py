"""The image-ingest policy: a file in the shared bucket, read through the shared reader.

Fail closed: any outcome but ``valid`` gives a disabled intake.
"""

from __future__ import annotations

from audittrace.services.image_ingest.effective_policy import EffectivePolicy
from audittrace.services.image_ingest.policy_schema import ImageIngestPolicySchema
from audittrace.services.image_ingest.policy_value import ImageIngestPolicy
from audittrace.services.runtime_config import outcomes
from audittrace.services.runtime_config.reader import RuntimeConfigReader
from audittrace.services.runtime_config.snapshot import ConfigSnapshot

__all__ = [
    "POLICY_KEY",
    "POLICY_MAX_BYTES",
    "READER",
    "ImageIngestPolicySchema",
    "current",
    "effective",
]

POLICY_KEY = "policy/image-ingest/policy.json"
POLICY_MAX_BYTES = 65536

READER: RuntimeConfigReader[ImageIngestPolicy] = RuntimeConfigReader(
    POLICY_KEY,
    ImageIngestPolicySchema(),
    max_bytes=POLICY_MAX_BYTES,
    refresh_s=60,
    max_stale_s=300,
)


def effective(snapshot: ConfigSnapshot[ImageIngestPolicy]) -> EffectivePolicy:
    """What the intake applies for one read."""
    value = snapshot.value
    if snapshot.outcome != outcomes.VALID or value is None:
        return EffectivePolicy(False, snapshot.outcome, None)
    return EffectivePolicy(
        value.enabled,
        snapshot.outcome,
        snapshot.sha256,
        value.accepted_formats,
        value.keep_original,
        value.corpus_max_items,
        value.private_max_items_per_owner,
    )


async def current(*, fresh: bool = False) -> EffectivePolicy:
    """The policy in force now; with ``fresh`` (a policy write, naming what it replaces)
    what the store holds, never a cached copy."""
    return effective(await (READER.stored() if fresh else READER.current()))
