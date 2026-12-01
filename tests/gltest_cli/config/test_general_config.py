from pathlib import Path
from typing import Any

import pytest
from genlayer_py.chains import studio_devnet, studionet

from gltest_cli.config.constants import (
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_CONTRACTS_DIR,
    TESTNET_CHAINS,
)
from gltest_cli.config.types import (
    GeneralConfig,
    NetworkConfigData,
    PathConfig,
    PluginConfig,
    UserConfig,
)


def test_general_config_artifacts_methods():
    """Test GeneralConfig artifacts directory methods."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData()},
        paths=PathConfig(contracts=Path("contracts"), artifacts=Path("user_artifacts")),
    )

    plugin_config = PluginConfig()
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Test get_artifacts_dir returns user config value when plugin config is not set
    assert general_config.get_artifacts_dir() == Path("user_artifacts")

    # Test set_artifacts_dir updates plugin config
    general_config.set_artifacts_dir(Path("plugin_artifacts"))
    assert general_config.get_artifacts_dir() == Path("plugin_artifacts")

    # Plugin config should take precedence
    assert general_config.plugin_config.artifacts_dir == Path("plugin_artifacts")


def test_studio_devnet_is_available_as_a_preconfigured_chain():
    config = GeneralConfig(
        user_config=UserConfig(
            networks={
                "studio_devnet": NetworkConfigData(
                    id=studio_devnet.id,
                    url=studio_devnet.rpc_urls["default"]["http"][0],
                    chain_type="studio_devnet",
                )
            },
            default_network="studio_devnet",
        )
    )

    chain = config.get_chain()
    assert chain.id == 61997
    assert chain.rpc_urls["default"]["http"] == ["https://studio-dev.genlayer.com/api"]
    assert config.check_studio_based_rpc()


def test_custom_studio_network_applies_its_id_and_url_to_the_chain():
    config = GeneralConfig(
        user_config=UserConfig(
            networks={
                "preview": NetworkConfigData(
                    id=62001,
                    url="https://preview.example/api",
                    chain_type="studionet",
                )
            },
            default_network="preview",
        )
    )

    chain = config.get_chain()
    assert chain.id == 62001
    assert chain.rpc_urls["default"]["http"] == ["https://preview.example/api"]
    assert studionet.id == 61999


def test_general_config_artifacts_default():
    """Test GeneralConfig artifacts directory with default values."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData()},
        paths=PathConfig(artifacts=DEFAULT_ARTIFACTS_DIR),
    )

    plugin_config = PluginConfig()
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Should return default artifacts directory
    assert general_config.get_artifacts_dir() == DEFAULT_ARTIFACTS_DIR


def test_general_config_artifacts_plugin_precedence():
    """Test that plugin config takes precedence over user config for artifacts."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData()},
        paths=PathConfig(artifacts=Path("user_artifacts")),
    )

    plugin_config = PluginConfig(artifacts_dir=Path("plugin_artifacts"))
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Plugin config should take precedence
    assert general_config.get_artifacts_dir() == Path("plugin_artifacts")


def test_general_config_artifacts_none_values():
    """Test GeneralConfig behavior when artifacts paths are None."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData()}, paths=PathConfig(artifacts=None)
    )

    plugin_config = PluginConfig(artifacts_dir=None)
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Should return None when both are None
    assert general_config.get_artifacts_dir() is None


def test_general_config_both_contracts_and_artifacts():
    """Test that both contracts and artifacts directories work together."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData()},
        paths=PathConfig(
            contracts=Path("src/contracts"), artifacts=Path("build/artifacts")
        ),
    )

    plugin_config = PluginConfig(
        contracts_dir=Path("custom/contracts"), artifacts_dir=Path("custom/artifacts")
    )

    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Both should return plugin values (precedence)
    assert general_config.get_contracts_dir() == Path("custom/contracts")
    assert general_config.get_artifacts_dir() == Path("custom/artifacts")


def test_general_config_mixed_precedence():
    """Test mixed precedence where only one path is overridden in plugin."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData()},
        paths=PathConfig(
            contracts=Path("user/contracts"), artifacts=Path("user/artifacts")
        ),
    )

    # Only override artifacts in plugin config
    plugin_config = PluginConfig(artifacts_dir=Path("plugin/artifacts"))
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Contracts should come from user config, artifacts from plugin config
    assert general_config.get_contracts_dir() == Path("user/contracts")
    assert general_config.get_artifacts_dir() == Path("plugin/artifacts")


def test_path_config_validation():
    """Test PathConfig validation for artifacts."""
    # Valid path configurations
    valid_config = PathConfig(contracts=Path("contracts"), artifacts=Path("artifacts"))
    assert valid_config.contracts == Path("contracts")
    assert valid_config.artifacts == Path("artifacts")

    # Strings are accepted at runtime and converted
    contracts: Any = "contracts"
    artifacts: Any = "artifacts"
    string_config = PathConfig(contracts=contracts, artifacts=artifacts)
    assert string_config.contracts == Path("contracts")
    assert string_config.artifacts == Path("artifacts")


def test_path_config_invalid_types():
    """Test PathConfig validation with invalid types."""
    not_a_path: Any = 123
    # Test invalid artifacts type
    with pytest.raises(ValueError, match="artifacts must be a string or Path"):
        PathConfig(artifacts=not_a_path)

    # Test invalid contracts type (existing validation)
    with pytest.raises(ValueError, match="contracts must be a string or Path"):
        PathConfig(contracts=not_a_path)


def test_general_config_contracts_default():
    """Test GeneralConfig contracts directory with default values."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData()},
        paths=PathConfig(contracts=DEFAULT_CONTRACTS_DIR),
    )

    plugin_config = PluginConfig()
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Should return default contracts directory
    assert general_config.get_contracts_dir() == DEFAULT_CONTRACTS_DIR


def test_general_config_leader_only_default():
    """Test GeneralConfig leader_only with default values."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData()},
    )

    plugin_config = PluginConfig()
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Should return False by default
    assert general_config.get_leader_only() is False


def test_general_config_leader_only_network_config():
    """Test GeneralConfig leader_only from network configuration."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData(leader_only=True)},
        default_network="localnet",
    )

    plugin_config = PluginConfig()
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Should return True from network config
    assert general_config.get_leader_only() is True


def test_general_config_leader_only_plugin_precedence():
    """Test that plugin config takes precedence over network config for leader_only."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData(leader_only=False)},
        default_network="localnet",
    )

    plugin_config = PluginConfig(leader_only=True)
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Plugin config should take precedence
    assert general_config.get_leader_only() is True


def test_general_config_leader_only_multiple_networks():
    """Test leader_only with multiple networks."""
    user_config = UserConfig(
        networks={
            "localnet": NetworkConfigData(leader_only=False),
            "testnet": NetworkConfigData(leader_only=True),
        },
        default_network="testnet",
    )

    plugin_config = PluginConfig()
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Should use the default network's leader_only value
    assert general_config.get_leader_only() is True

    # Change network via plugin config
    plugin_config.network_name = "localnet"
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)
    assert general_config.get_leader_only() is False


def test_general_config_leader_only_network_not_found():
    """Test leader_only when selected network is not found."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData(leader_only=True)},
        default_network="localnet",
    )

    plugin_config = PluginConfig(network_name="nonexistent")
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Should return False when network is not found
    assert general_config.get_leader_only() is False


def test_check_local_rpc_with_localnet():
    """Test check_local_rpc when chain_type=localnet."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData(chain_type="localnet")},
        default_network="localnet",
    )

    plugin_config = PluginConfig()
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    assert general_config.check_local_rpc() is True


def test_check_local_rpc_with_non_localnet():
    """Test check_local_rpc when chain!=localnet."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData(chain_type="studionet")},
        default_network="localnet",
    )

    plugin_config = PluginConfig()
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    assert general_config.check_local_rpc() is False


def test_check_local_rpc_with_plugin_override():
    """Test check_local_rpc with plugin config RPC URL override."""
    user_config = UserConfig(
        networks={
            "localnet": NetworkConfigData(
                url="https://external.com", chain_type="localnet"
            )
        },
        default_network="localnet",
    )

    plugin_config = PluginConfig(rpc_url="http://localhost:9000")
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Plugin config should take precedence
    assert general_config.check_local_rpc() is True


def test_check_studio_based_rpc_with_studionet():
    """Test check_studio_based_rpc when chain_type=studionet."""
    user_config = UserConfig(
        networks={"studionet": NetworkConfigData(chain_type="studionet")},
        default_network="studionet",
    )

    plugin_config = PluginConfig()
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    assert general_config.check_studio_based_rpc() is True


def test_check_studio_based_rpc_with_localnet():
    """Test check_studio_based_rpc when chain_type=localnet."""
    user_config = UserConfig(
        networks={"localnet": NetworkConfigData(chain_type="localnet")},
        default_network="localnet",
    )

    plugin_config = PluginConfig()
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    assert general_config.check_studio_based_rpc() is True


@pytest.mark.parametrize("chain_type", list(TESTNET_CHAINS))
def test_check_studio_based_rpc_with_non_studionet(chain_type):
    """Test check_studio_based_rpc when chain!=studionet and chain!=localnet."""
    user_config = UserConfig(
        networks={"testnet": NetworkConfigData(chain_type=chain_type)},
        default_network="testnet",
    )

    plugin_config = PluginConfig()
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    assert general_config.check_studio_based_rpc() is False


def test_check_studio_based_rpc_with_plugin_override():
    """Test check_studio_based_rpc with plugin config RPC URL override."""
    # User config has external URL, but plugin overrides with GenLayer domain
    user_config = UserConfig(
        networks={
            "studionet": NetworkConfigData(
                url="https://external.com", chain_type="studionet"
            )
        },
        default_network="studionet",
    )

    plugin_config = PluginConfig(rpc_url="https://api.genlayer.com:9000")
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Plugin config should take precedence
    assert general_config.check_studio_based_rpc() is True

    # Test opposite case: user has GenLayer domain, plugin overrides with external
    user_config2 = UserConfig(
        networks={
            "testnet": NetworkConfigData(
                url="https://api.genlayer.com", chain_type="testnet_bradbury"
            )
        },
        default_network="testnet",
    )

    plugin_config2 = PluginConfig(rpc_url="https://external.com:9000")
    general_config2 = GeneralConfig(
        user_config=user_config2, plugin_config=plugin_config2
    )

    # Plugin config should take precedence
    assert general_config2.check_studio_based_rpc() is False


def test_general_config_get_chain_type_with_plugin_override():
    """Test that plugin chain overrides network config chain."""
    # Set up user config with localnet network (which has chain_type="localnet" by default)
    user_config = UserConfig(
        networks={
            "localnet": NetworkConfigData(
                url="http://localhost:8545", chain_type="localnet"
            )
        },
        default_network="localnet",
    )

    # Plugin config with chain override
    plugin_config = PluginConfig(chain_type="studionet")
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Chain should be overridden by plugin config
    assert general_config.get_chain_type() == "studionet"
    assert general_config.get_network_name() == "localnet"


def test_general_config_get_chain_type_without_plugin_override():
    """Test that get_chain_type uses network config when plugin chain is None."""
    user_config = UserConfig(
        networks={
            "localnet": NetworkConfigData(
                url="http://localhost:8545", chain_type="localnet"
            )
        },
        default_network="localnet",
    )

    # Plugin config without chain override
    plugin_config = PluginConfig(chain_type=None)
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Should use network's chain
    assert general_config.get_chain_type() == "localnet"


def test_general_config_get_chain_type_invalid_plugin_chain():
    """Test that invalid plugin chain_type raises ValueError."""
    user_config = UserConfig(
        networks={
            "localnet": NetworkConfigData(
                url="http://localhost:8545", chain_type="localnet"
            )
        },
        default_network="localnet",
    )

    # Plugin config with invalid chain
    plugin_config = PluginConfig(chain_type="invalid_chain")
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Should raise ValueError for invalid chain
    with pytest.raises(ValueError, match="Unknown chain type: invalid_chain"):
        general_config.get_chain_type()


def test_general_config_get_chain_with_plugin_override():
    """Test that get_chain returns correct chain object with plugin override."""
    from genlayer_py.chains import studionet

    user_config = UserConfig(
        networks={
            "localnet": NetworkConfigData(
                url="http://localhost:8545", chain_type="localnet"
            )
        },
        default_network="localnet",
    )

    # Plugin config overrides to studionet
    plugin_config = PluginConfig(chain_type="studionet")
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Should return studionet chain object
    assert general_config.get_chain() == studionet


def test_general_config_chain_methods_compatibility():
    """Test that check_local_rpc and check_studio_based_rpc work with plugin override."""
    user_config = UserConfig(
        networks={
            "testnet": NetworkConfigData(
                url="http://testnet:8545", chain_type="testnet_bradbury"
            )
        },
        default_network="testnet",
    )

    # Override to localnet via plugin
    plugin_config = PluginConfig(chain_type="localnet")
    general_config = GeneralConfig(user_config=user_config, plugin_config=plugin_config)

    # Should report as local RPC even though network is testnet
    assert general_config.check_local_rpc() is True
    assert general_config.check_studio_based_rpc() is True

    # Override to studionet
    plugin_config2 = PluginConfig(chain_type="studionet")
    general_config2 = GeneralConfig(
        user_config=user_config, plugin_config=plugin_config2
    )

    assert general_config2.check_local_rpc() is False
    assert general_config2.check_studio_based_rpc() is True
