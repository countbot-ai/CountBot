"""Rapid-MLX 本地 Provider 回归测试。"""

from backend.modules.providers import create_provider
from backend.modules.providers.registry import (
    find_provider_by_api_base,
    get_provider_metadata,
)
from backend.modules.providers.runtime import LOCAL_PROVIDER_IDS


def test_rapid_mlx_is_a_local_provider():
    meta = get_provider_metadata("rapid_mlx")

    assert meta is not None
    assert meta.name == "Rapid-MLX"
    assert meta.default_api_base == "http://127.0.0.1:8000/v1"
    assert meta.provider_group == "local"
    assert "rapid_mlx" in LOCAL_PROVIDER_IDS


def test_factory_uses_the_local_endpoint_without_a_key():
    provider = create_provider(provider_id="rapid_mlx")

    assert provider.api_base == "http://127.0.0.1:8000/v1"


def test_api_base_lookup_does_not_collide_with_vllm():
    assert find_provider_by_api_base("http://127.0.0.1:8000/v1").id == "rapid_mlx"
    assert find_provider_by_api_base("http://localhost:8000/v1").id == "vllm"
