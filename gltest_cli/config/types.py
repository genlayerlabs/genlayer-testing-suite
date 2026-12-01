from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from genlayer_py.types import GenLayerChain

from gltest_cli.config.constants import (
    CHAINS,
    DEFAULT_FEE_PROFILE_HEADROOM,
    DEFAULT_LEADER_ONLY,
    DEFAULT_WAIT_INTERVAL,
    DEFAULT_WAIT_RETRIES,
    PRECONFIGURED_NETWORKS,
    PRESET_CHAINS,
    STUDIO_CHAINS,
)


@dataclass
class PluginConfig:
    contracts_dir: Path | None = None
    artifacts_dir: Path | None = None
    rpc_url: str | None = None
    default_wait_interval: int | None = None
    default_wait_retries: int | None = None
    network_name: str | None = None
    leader_only: bool = False
    chain_type: str | None = None
    fee_profile_path: Path | None = None
    fee_profile_headroom: float | None = None


@dataclass
class NetworkConfigData:
    id: int | None = None
    url: str | None = None
    accounts: list[str] | None = None
    from_account: str | None = None
    leader_only: bool = False
    default_wait_interval: int | None = None
    default_wait_retries: int | None = None
    chain_type: str | None = None

    def __post_init__(self):
        if self.id is not None and not isinstance(self.id, int):
            raise ValueError("id must be an integer")
        if self.url is not None and not isinstance(self.url, str):
            raise ValueError("url must be a string")
        if self.accounts is not None:
            if not isinstance(self.accounts, list):
                raise ValueError("accounts must be a list")
            if not all(isinstance(acc, str) for acc in self.accounts):
                raise ValueError("accounts must be strings")
        if self.from_account is not None and not isinstance(self.from_account, str):
            raise ValueError("from_account must be a string")
        if not isinstance(self.leader_only, bool):
            raise TypeError("leader_only must be a boolean")
        if self.default_wait_interval is not None and not isinstance(
            self.default_wait_interval, int
        ):
            raise ValueError("default_wait_interval must be an integer")
        if self.default_wait_retries is not None and not isinstance(
            self.default_wait_retries, int
        ):
            raise ValueError("default_wait_retries must be an integer")
        if self.chain_type is not None and not isinstance(self.chain_type, str):
            raise ValueError("chain_type must be a string")


@dataclass
class PathConfig:
    contracts: Path | None = None
    artifacts: Path | None = None

    def __post_init__(self):
        if self.contracts is not None and not isinstance(self.contracts, (str, Path)):
            raise ValueError("contracts must be a string or Path")
        if self.artifacts is not None and not isinstance(self.artifacts, (str, Path)):
            raise ValueError("artifacts must be a string or Path")
        # Callers read these as Path, so strings are converted
        if self.contracts is not None:
            self.contracts = Path(self.contracts)
        if self.artifacts is not None:
            self.artifacts = Path(self.artifacts)


@dataclass
class UserConfig:
    networks: dict[str, NetworkConfigData] = field(default_factory=dict)
    paths: PathConfig = field(default_factory=PathConfig)
    environment: str | None = None
    default_network: str | None = None

    def __post_init__(self):
        if not isinstance(self.networks, dict):
            raise ValueError("networks must be a dictionary")

        if not isinstance(self.paths, PathConfig):
            raise ValueError("paths must be a PathConfig instance")

        if self.environment is not None and not isinstance(self.environment, str):
            raise ValueError("environment must be a string")

        if self.default_network is not None and not isinstance(
            self.default_network, str
        ):
            raise ValueError("default_network must be a string")

        # Validate network configurations
        for name, network_config in self.networks.items():
            if not isinstance(network_config, NetworkConfigData):
                raise ValueError(f"network {name} must be a NetworkConfigData instance")


@dataclass
class GeneralConfig:
    user_config: UserConfig = field(default_factory=UserConfig)
    plugin_config: PluginConfig = field(default_factory=PluginConfig)

    def get_contracts_dir(self) -> Path:
        if self.plugin_config.contracts_dir is not None:
            return self.plugin_config.contracts_dir
        if self.user_config.paths.contracts is None:
            raise ValueError("Contracts directory is not configured")
        return self.user_config.paths.contracts

    def set_contracts_dir(self, contracts_dir: Path):
        self.plugin_config.contracts_dir = contracts_dir

    def get_artifacts_dir(self) -> Path | None:
        if self.plugin_config.artifacts_dir is not None:
            return self.plugin_config.artifacts_dir
        return self.user_config.paths.artifacts

    def set_artifacts_dir(self, artifacts_dir: Path):
        self.plugin_config.artifacts_dir = artifacts_dir

    def get_analysis_dir(self) -> Path:
        artifacts_dir = self.get_artifacts_dir()
        if artifacts_dir is None:
            raise ValueError("Artifacts directory is not configured")
        return artifacts_dir / "analysis"

    def get_networks_keys(self) -> list[str]:
        return list(self.user_config.networks.keys())

    def get_rpc_url(self) -> str:
        if self.plugin_config.rpc_url is not None:
            return self.plugin_config.rpc_url
        network_name = self.get_network_name()
        if network_name not in self.user_config.networks:
            raise ValueError(
                f"Unknown network: {network_name}, possible values: {self.get_networks_keys()}"
            )
        url = self.user_config.networks[network_name].url
        if url is None:
            raise ValueError(f"Network {network_name} has no url")
        return url

    def _network_config(self, network_name: str | None) -> NetworkConfigData:
        if network_name is None:
            network_name = self.user_config.default_network
        if network_name is None:
            raise ValueError("No network selected and no default network configured")
        return self.user_config.networks[network_name]

    def get_default_account_key(self, network_name: str | None = None) -> str | None:
        return self._network_config(network_name).from_account

    def get_accounts_keys(self, network_name: str | None = None) -> list[str]:
        return self._network_config(network_name).accounts or []

    def get_chain_type(self) -> str:
        # If chain_type is explicitly set via CLI, use it
        if self.plugin_config.chain_type is not None:
            if self.plugin_config.chain_type not in CHAINS:
                raise ValueError(
                    f"Unknown chain type: {self.plugin_config.chain_type}. "
                    f"Valid values: {', '.join(CHAINS)}"
                )
            return self.plugin_config.chain_type

        network_name = self.get_network_name()
        if network_name not in self.user_config.networks:
            raise ValueError(
                f"Unknown network: {network_name}, possible values: {self.get_networks_keys()}"
            )
        network_config = self.user_config.networks[network_name]
        # For preconfigured networks, use its chain type
        if network_name in PRECONFIGURED_NETWORKS:
            chain_type = network_config.chain_type
        else:
            # For custom networks, chain_type field is required
            chain_type = network_config.chain_type
            if not chain_type:
                raise ValueError(
                    f"Custom network {network_name} must specify a 'chain_type' field. "
                    f"Valid values: {', '.join(CHAINS)}"
                )

        if chain_type is None or chain_type not in CHAINS:
            raise ValueError(
                f"Unknown chain type: {chain_type}. "
                f"Valid values: {', '.join(CHAINS)}"
            )
        return chain_type

    def get_chain(self) -> GenLayerChain:
        chain_type = self.get_chain_type()
        chain = deepcopy(PRESET_CHAINS[chain_type])

        # The selected network is the runtime authority. This is especially
        # important for custom Studio deployments: the endpoint and chain ID
        # must travel together or signed transactions use the preset's ID.
        network_config = self.user_config.networks.get(self.get_network_name())
        uses_network_chain_type = self.plugin_config.chain_type is None or (
            network_config is not None
            and self.plugin_config.chain_type == network_config.chain_type
        )
        if (
            uses_network_chain_type
            and network_config is not None
            and network_config.id is not None
        ):
            chain.id = network_config.id
        rpc_url = (
            self.get_rpc_url()
            if uses_network_chain_type or self.plugin_config.rpc_url is not None
            else None
        )
        if rpc_url:
            chain.rpc_urls["default"]["http"] = [rpc_url]
        return chain

    def get_default_wait_interval(self) -> int:
        if self.plugin_config.default_wait_interval is not None:
            return self.plugin_config.default_wait_interval
        network_name = self._selected_network_name()
        if network_name in self.user_config.networks:
            network_config = self.user_config.networks[network_name]
            if network_config.default_wait_interval is not None:
                return network_config.default_wait_interval
        return DEFAULT_WAIT_INTERVAL

    def get_default_wait_retries(self) -> int:
        if self.plugin_config.default_wait_retries is not None:
            return self.plugin_config.default_wait_retries
        network_name = self._selected_network_name()
        if network_name in self.user_config.networks:
            network_config = self.user_config.networks[network_name]
            if network_config.default_wait_retries is not None:
                return network_config.default_wait_retries
        return DEFAULT_WAIT_RETRIES

    def _selected_network_name(self) -> str | None:
        if self.plugin_config.network_name is not None:
            return self.plugin_config.network_name
        return self.user_config.default_network

    def get_network_name(self) -> str:
        network_name = self._selected_network_name()
        if network_name is None:
            raise ValueError("No network selected and no default network configured")
        return network_name

    def get_leader_only(self) -> bool:
        if self.plugin_config.leader_only:
            return True
        network_name = self._selected_network_name()
        if network_name in self.user_config.networks:
            network_config = self.user_config.networks[network_name]
            return network_config.leader_only
        return DEFAULT_LEADER_ONLY

    def get_fee_profile_path(self) -> Path | None:
        return self.plugin_config.fee_profile_path

    def get_fee_profile_headroom(self) -> float:
        if self.plugin_config.fee_profile_headroom is not None:
            return self.plugin_config.fee_profile_headroom
        return DEFAULT_FEE_PROFILE_HEADROOM

    def check_local_rpc(self) -> bool:
        return self.get_chain_type() == "localnet"

    def check_studio_based_rpc(self) -> bool:
        return self.get_chain_type() in STUDIO_CHAINS
