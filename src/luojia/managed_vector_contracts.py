"""Pure data contracts for the opt-in isolated managed build profile."""
import math
from luojia.store_contracts import BackendProfile

BUILD_PROFILE = BackendProfile(provider="chroma", backend_version="1.5.9", profile_version="r2-managed-build-v1")
IDENTITY_KEYS = frozenset({"r2_identity", "r2_profile"})


def business_metadata(value):
    if value is None:
        return {}
    if type(value) is not dict:
        raise ValueError("invalid_business_metadata")
    copied = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip() or key.startswith("r2_"):
            raise ValueError("reserved_or_invalid_metadata_key")
        if key.startswith("hnsw:") and (key != "hnsw:space" or item != "cosine"):
            raise ValueError("index_configuration_is_not_business_metadata")
        if type(item) not in (str, int, float, bool) or (type(item) is float and not math.isfinite(item)):
            raise ValueError("invalid_business_metadata_value")
        copied[key] = item
    return copied
