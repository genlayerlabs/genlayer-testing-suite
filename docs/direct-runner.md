# Direct Execution Mode

Run GenLayer intelligent contracts directly in Python for ultra-fast unit testing.

## Overview

The Direct Runner executes contract code in-memory without the GenLayer simulator. This provides:

- **Speed**: ~milliseconds per test vs minutes with simulator
- **Simplicity**: No Docker, no RPC, no network setup
- **Cheatcodes**: Foundry-style test utilities (prank, snapshot, expect_revert)

### When to Use Each Mode

| Direct Mode | Simulator Mode |
|-------------|----------------|
| Unit tests | Integration tests |
| Rapid iteration | Consensus validation |
| CI/CD pipelines | Multi-validator scenarios |
| Logic validation | Full network behavior |

## Installation

Direct mode is included in `genlayer-test`. No additional installation needed.

```bash
pip install genlayer-test
```

## Quick Start

```python
def test_storage(direct_vm, direct_deploy):
    # Deploy contract
    storage = direct_deploy("contracts/Storage.py", "initial")

    # Interact
    assert storage.get_storage() == "initial"
    storage.update_storage("updated")
    assert storage.get_storage() == "updated"
```

Run with pytest:

```bash
pytest tests/ -v
```

## Fixtures

### `direct_vm`

The VM context providing cheatcodes and state management.

```python
def test_example(direct_vm):
    direct_vm.sender = some_address
    direct_vm.warp("2024-06-15T12:00:00Z")
```

### `direct_deploy`

Factory function for deploying contracts.

```python
def test_deploy(direct_deploy):
    # With constructor args
    token = direct_deploy("contracts/Token.py", "MyToken", "MTK", 1000000)

    # With keyword args
    registry = direct_deploy(
        "contracts/Registry.py",
        admin="0x1234...",
        fee_rate=100
    )
```

### Address Fixtures

| Fixture | Description |
|---------|-------------|
| `direct_alice` | Test address (deterministic) |
| `direct_bob` | Test address (deterministic) |
| `direct_charlie` | Test address (deterministic) |
| `direct_owner` | Default sender address |
| `direct_accounts` | List of 10 test addresses |

**Note**: Address fixtures created before contract deployment return `bytes`. After deployment (when genlayer is loaded), use `create_address()` for proper `Address` objects:

```python
def test_addresses(direct_vm, direct_deploy):
    contract = direct_deploy("contracts/MyContract.py")

    # Now create addresses (returns Address objects)
    from gltest.direct import create_address
    alice = create_address("alice")
    bob = create_address("bob")

    direct_vm.sender = alice
    # alice.as_hex now works
```

## Cheatcodes

### Changing Sender

```python
def test_sender(direct_vm, direct_deploy):
    contract = direct_deploy("contracts/Token.py")

    from gltest.direct import create_address
    alice = create_address("alice")
    bob = create_address("bob")

    # Set sender for subsequent calls
    direct_vm.sender = alice
    contract.mint(1000)

    direct_vm.sender = bob
    contract.mint(500)
```

### Pranking

Temporarily change sender for a single operation:

```python
def test_prank(direct_vm, direct_deploy):
    contract = direct_deploy("contracts/Token.py")

    from gltest.direct import create_address
    alice = create_address("alice")
    bob = create_address("bob")

    direct_vm.sender = alice

    # Temporarily act as bob
    with direct_vm.prank(bob):
        contract.approve(alice, 100)  # Called as bob

    # Back to alice
    contract.transfer_from(bob, alice, 50)  # Called as alice
```

For persistent pranking:

```python
direct_vm.startPrank(bob)
contract.method1()  # As bob
contract.method2()  # As bob
direct_vm.stopPrank()
```

### Snapshots

Save and restore full VM state (storage, balances, mocks, sender, prank stack, captured validators):

```python
def test_snapshots(direct_vm, direct_deploy):
    token = direct_deploy("contracts/Token.py")

    from gltest.direct import create_address
    alice = create_address("alice")

    direct_vm.sender = alice
    token.mint(1000)

    # Take snapshot
    snap_id = direct_vm.snapshot()

    # Modify state
    token.burn(500)
    assert token.balance_of(alice) == 500

    # Revert to snapshot
    direct_vm.revert(snap_id)
    assert token.balance_of(alice) == 1000
```

### Expecting Reverts

Test that operations fail correctly:

```python
def test_reverts(direct_vm, direct_deploy):
    token = direct_deploy("contracts/Token.py")

    from gltest.direct import create_address
    alice = create_address("alice")
    bob = create_address("bob")

    direct_vm.sender = alice
    token.mint(100)

    # Expect any revert
    with direct_vm.expect_revert():
        token.transfer(bob, 1000)  # Insufficient balance

    # Expect specific message
    with direct_vm.expect_revert("Insufficient balance"):
        token.transfer(bob, 1000)
```

### Setting Balances

```python
def test_balances(direct_vm):
    from gltest.direct import create_address
    alice = create_address("alice")

    direct_vm.deal(alice, 1000000)  # Set native balance
```

### Time Manipulation

```python
def test_time(direct_vm, direct_deploy):
    contract = direct_deploy("contracts/TimeLock.py")

    # Set block timestamp (ISO format)
    direct_vm.warp("2024-12-31T23:59:59Z")

    contract.check_deadline()
```

**Note**: In GLSim (server mode), use `sim_increaseTime` / `sim_setTime` RPC methods for Anvil-style cumulative time offsets. See [Studio Runner — GLSim Time Manipulation](studio-runner.md#glsim-time-manipulation).

## Mocking Nondet Operations

Direct mode requires mocking `gl.nondet` operations (web requests, LLM calls).

### Web Mocks

```python
def test_web_mock(direct_vm, direct_deploy):
    # Register mock before contract calls
    direct_vm.mock_web(
        r"api\.coingecko\.com/.*bitcoin",  # URL pattern (regex)
        {
            "status": 200,
            "body": '{"price": 50000}',
            "method": "GET"
        }
    )

    oracle = direct_deploy("contracts/PriceOracle.py")
    price = oracle.get_btc_price()
    assert price == 50000
```

### LLM Mocks

```python
def test_llm_mock(direct_vm, direct_deploy):
    # Register mock before contract calls
    direct_vm.mock_llm(
        r"analyze.*sentiment",  # Prompt pattern (regex)
        "positive"              # Response
    )

    analyzer = direct_deploy("contracts/SentimentAnalyzer.py")
    result = analyzer.analyze("analyze the sentiment of: I love this!")
    assert result == "positive"
```

The response is the model's text, as GenVM returns it. For `exec_prompt(..., response_format="json")` mock the JSON
text, such as `json.dumps({"score": 1})`, and the SDK parses it

### Clearing Mocks

```python
direct_vm.clear_mocks()  # Remove all registered mocks
```

### Strict Mocks

Enable strict mode to detect mocks that are registered but never matched:

```python
direct_vm.strict_mocks = True

direct_vm.mock_web(r"api\.example\.com", {"status": 200, "body": "{}"})
direct_vm.mock_llm(r"unused pattern", "never called")

# On clear_mocks() or VM cleanup, a RuntimeWarning is emitted
# for each mock that was never matched.
```

## Validator Testing

Test the leader/validator consensus logic of `gl.vm.run_nondet` blocks.

After a contract method calls `run_nondet`, the leader result and validator
function are captured. Call `vm.run_validator()` to execute the validator
against the leader's result — optionally after swapping mocks so the
validator sees different external data.

```python
def test_validator_agrees(direct_vm, direct_deploy):
    contract = direct_deploy("contracts/Oracle.py")

    # Register mocks and call the method (runs leader_fn)
    direct_vm.mock_web(r"api\.example\.com", {"status": 200, "body": '{"price": 100}'})
    direct_vm.mock_llm(r".*", "100")
    contract.update_price()

    # Same mocks still active -> validator agrees
    assert direct_vm.run_validator() is True


def test_validator_disagrees(direct_vm, direct_deploy):
    contract = direct_deploy("contracts/Oracle.py")

    direct_vm.mock_web(r"api\.example\.com", {"status": 200, "body": '{"price": 100}'})
    direct_vm.mock_llm(r".*", "100")
    contract.update_price()

    # Swap mocks -> validator gets different data
    direct_vm.clear_mocks()
    direct_vm.mock_web(r"api\.example\.com", {"status": 200, "body": '{"price": 999}'})
    direct_vm.mock_llm(r".*", "999")

    assert direct_vm.run_validator() is False
```

### run_validator options

```python
# Run the most recent captured validator (default)
direct_vm.run_validator()

# Run a specific validator by index (if multiple run_nondet calls)
direct_vm.run_validator(index=0)

# Override the leader result
direct_vm.run_validator(leader_result=custom_data)

# Simulate a leader error
direct_vm.run_validator(leader_error=ValueError("timeout"))

# Clear captured validators
direct_vm.clear_validators()
```

## Pickling Validation

In production, `run_nondet` serializes closures via cloudpickle for the
WASM boundary. Direct mode skips this. Enable pickle checking to catch
closures that would fail in production:

```python
direct_vm.check_pickling = True
# Now every run_nondet call tries cloudpickle.dumps() on leader_fn
# and validator_fn, emitting a RuntimeWarning on failure.
```

## SDK Version Handling

Direct mode and glsim download and cache the GenVM release `GENVM_VERSION` names, or the newest one, and load the SDK
runners the contract's header depends on:

```python
# v0.4.0
# { "Depends": "py-genlayer:abc123..." }

import genlayer as gl

class MyContract(gl.contract.Contract):
    ...
```

The first comment line, `# v0.4.0`, is the GenVM version the contract is written for; a multi-file contract keeps it in
a `version` file beside its `runner.json`. As the GenVM manager does, the major of that version picks the executor line,
the newest line of that major, and runners are looked up only among that line's. Without a version line the contract
runs on the newest line. A prebuilt tree (`GENVM_PREBUILT_DIR`) names its lines, so a major it ships no line for fails
the deploy; a release does not name the line its `runners/` serve, so any major runs there. As in the manager, a
prerelease suffix does not order lines, and a tree with 2 lines of 1 version, such as `v0.3.0` and `v0.3.0-rc1`, is
rejected.

Every GenVM line so far is major 0, so contracts run on the newest line whatever they declare, and runners only the v0.2
line ships, kept in `executor/v0.2.17/legacy-runners`, no longer load; the error names the line that has them.

SDKs are cached in `~/.cache/gltest-direct/`.

## Limitations

Direct mode does **not** support:

- Full multi-validator consensus (use `vm.run_validator()` for single-validator testing)
- Actual RPC/network calls
- Gas metering
- Cross-contract calls via address (use ContractRegistry pattern for multi-contract)
- Persistence between test runs

For these features, use Simulator mode.

## Example: Complete Test Suite

```python
"""tests/test_token.py"""

import pytest
from gltest.direct import create_address


class TestToken:
    """Token contract tests using direct mode."""

    def test_mint(self, direct_vm, direct_deploy):
        token = direct_deploy("contracts/Token.py", "Test", "TST")

        alice = create_address("alice")
        direct_vm.sender = alice

        token.mint(1000)
        assert token.balance_of(alice) == 1000

    def test_transfer(self, direct_vm, direct_deploy):
        token = direct_deploy("contracts/Token.py", "Test", "TST")

        alice = create_address("alice")
        bob = create_address("bob")

        direct_vm.sender = alice
        token.mint(1000)
        token.transfer(bob, 100)

        assert token.balance_of(alice) == 900
        assert token.balance_of(bob) == 100

    def test_transfer_insufficient_balance(self, direct_vm, direct_deploy):
        token = direct_deploy("contracts/Token.py", "Test", "TST")

        alice = create_address("alice")
        bob = create_address("bob")

        direct_vm.sender = alice
        token.mint(100)

        with direct_vm.expect_revert("Insufficient balance"):
            token.transfer(bob, 1000)

    def test_snapshot_revert(self, direct_vm, direct_deploy):
        token = direct_deploy("contracts/Token.py", "Test", "TST")

        alice = create_address("alice")
        direct_vm.sender = alice
        token.mint(1000)

        snap = direct_vm.snapshot()
        token.burn(500)
        assert token.balance_of(alice) == 500

        direct_vm.revert(snap)
        assert token.balance_of(alice) == 1000
```

Run:

```bash
pytest tests/test_token.py -v

# Output:
# tests/test_token.py::TestToken::test_mint PASSED
# tests/test_token.py::TestToken::test_transfer PASSED
# tests/test_token.py::TestToken::test_transfer_insufficient_balance PASSED
# tests/test_token.py::TestToken::test_snapshot_revert PASSED
#
# ======================== 4 passed in 0.15s ========================
```

## Troubleshooting

### "No module named 'genlayer'"

The SDK couldn't be loaded. Check:
1. Contract has valid version header or SDK is cached
2. `~/.cache/gltest-direct/` has downloaded SDKs

### "DecodingError: unexpected end of memory"

Message context wasn't injected properly. This usually means:
1. Contract was imported before VM activation
2. Module caching issue between tests

Solution: Ensure `direct_vm.activate()` is called (fixtures do this automatically).

### Address has no `.as_hex` attribute

Addresses created before genlayer loads are `bytes`. Create addresses after deploying:

```python
def test_example(direct_vm, direct_deploy):
    contract = direct_deploy(...)  # Loads genlayer

    # Now create_address returns Address objects
    from gltest.direct import create_address
    alice = create_address("alice")
    alice.as_hex  # Works!
```

### Mock not found for URL/prompt

Direct mode requires explicit mocks for all nondet operations:

```python
direct_vm.mock_web(r".*example\.com.*", {"status": 200, "body": "{}"})
direct_vm.mock_llm(r".*", "default response")  # Catch-all
```
