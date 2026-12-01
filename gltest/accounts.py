from eth_account.signers.local import LocalAccount
from eth_typing import HexStr
from genlayer_py import create_account

from gltest_cli.config.general import get_general_config


def create_accounts(n_accounts: int):
    """Creates n new accounts with random private keys."""
    return [create_account() for _ in range(n_accounts)]


def get_accounts() -> list[LocalAccount]:
    """Returns all configured accounts for the current network."""
    general_config = get_general_config()
    selected_network = general_config.get_network_name()
    accounts = general_config.get_accounts_keys(selected_network)
    return [create_account(HexStr(account)) for account in accounts]


def get_default_account() -> LocalAccount:
    """Returns the default account for the current network."""
    general_config = get_general_config()
    selected_network = general_config.get_network_name()
    default_account_key = general_config.get_default_account_key(selected_network)
    # Without a configured key genlayer-py generates a fresh account
    return create_account(
        HexStr(default_account_key) if default_account_key is not None else None
    )
