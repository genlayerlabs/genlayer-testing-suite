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

## Runners and SDK Versions

Direct mode and glsim download and cache the GenVM release `GENVM_VERSION` names, or the newest one, and set a contract
up the way GenVM does, from the runners its header names:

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
the deploy with `invalid_contract major_mismatch`, as the newest line rejects it in GenVM; a release does not name the
line its `runners/` serve, so any major runs there. As in the manager, a prerelease suffix does not order lines, and a
tree with 2 lines of 1 version, such as `v0.3.0` and `v0.3.0-rc1`, is rejected.

Every GenVM line so far is major 0, so contracts run on the newest line whatever they declare, and runners only the v0.2
line ships, kept in `executor/v0.2.17/legacy-runners`, no longer load; the error names the line that has them.

### Runner Actions

The header, or a multi-file contract's `runner.json`, is applied action by action as GenVM's executor applies it, with
the same errors for a malformed `runner.json`:

| Action | In direct mode |
|---|---|
| `Depends` | Loads the runner from the release and applies its `runner.json`, once per runner, recursively |
| `With` | Runs its action against another runner's files, `contract` being the contract itself |
| `MapFile` | Maps a file, or a directory when `file` ends with `/`, into the contract's filesystem |
| `AddEnv` | Sets a variable, expanding `${NAME}` from earlier ones |
| `Seq`, `When` | Sequence; `When` tests deterministic mode, which the contract runs in |
| `SetArgs`, `LinkWasm` | Checked, then ignored: the test's Python takes no wasm arguments or modules |
| `StartWasm` | Ends the actions; starting `cpython` runs the contract in the test's own Python |

The mapped files are laid out in a directory per contract under `~/.cache/gltest-direct/roots/`. While the VM is active,
absolute paths under the top directories the runners map, such as `/contract/` and `/models/`, resolve there for `open`,
`os.stat`, `os.listdir`, `pathlib` and what builds on them, so a multi-file contract reads `/contract/data.json` and
`genlayer_embeddings` finds its model under `/models/`. They are read-only: a path under them that the runners do not
map is missing, and opening one for writing fails with `EROFS`, without reaching the host; `os.mkdir`, `os.remove` and
other calls that change the filesystem are not redirected and act on the host. The variables the runners set are in
`os.environ`, and `PYTHONPATH` becomes the front of `sys.path`. A contract call, including its constructor, sees only its
own contract's files and variables; test code sees those of every contract it deployed, the latest first. All of it is
undone when the VM deactivates. The `cpython` runner's own files are not used: the test's Python stands in for it, so
`numpy` comes from the test environment

`chain:` runner ids are not supported, and `custom:` ones never resolve, as no contract registers runners in direct mode

Releases are cached in `~/.cache/gltest-direct/`.

## Embeddings

`genlayer_embeddings.SentenceTransformer` runs the real model the runners ship, `all-MiniLM-L6-v2`: building it takes
about 1.5 s once per process, and embedding a tweet about 10 ms, more on a busy machine, where numpy's threads compete for
cores; on a few cores `OPENBLAS_NUM_THREADS=1` is faster. For speed it can be mocked instead: `"mock"` returns
a 384-dimension unit vector derived from a hash of the text, so equal texts embed equally and different texts carry no
meaning. `SentenceTransformerFromPath` is mocked the same way

| Where | Setting | Scope |
|---|---|---|
| `direct_vm.embeddings = "mock"` | `real`, `mock` or `None` | The VM, beats everything below |
| `@pytest.mark.embeddings("mock")` | `real` or `mock` | One test, as the starting `direct_vm.embeddings` |
| `--embeddings mock` | `real` or `mock` | The pytest run |
| `GLTEST_EMBEDDINGS=mock` | `real` or `mock` | The process, also glsim |
| Default | `real` | |

Contracts share 1 `genlayer_embeddings` module, which each deploy points at the mode in effect. Changing
`direct_vm.embeddings` mid-test therefore takes effect at the next deploy, and then for every contract that looks the
model up through the module, deployed earlier or not; a contract that imported `SentenceTransformer` by name keeps the
mode of its own deploy.

glsim takes `glsim --embeddings mock`, or `create_app(embeddings="mock")`.

## Limitations

Direct mode does **not** support:

- Full multi-validator consensus (use `vm.run_validator()` for single-validator testing)
- Actual RPC/network calls
- Gas metering
- Cross-contract calls via address (use ContractRegistry pattern for multi-contract)
- Persistence between test runs

For these features, use Simulator mode.

Where direct mode differs from GenVM:

- Runner actions are applied in deterministic mode only: nondeterministic blocks run with the same files and environment,
  where GenVM takes the `When` `!det` branches for them
- Contracts share the test's interpreter: a module imported for one contract, such as `genlayer`, serves all, and the
  `PYTHONPATH` entries of every deployed contract's runners stay on `sys.path` until the VM deactivates
- Nothing prunes `~/.cache/gltest-direct/`: `roots/` gains a directory for each distinct contract source, `runners/`
  and `pycache/` keep every runner extracted and compiled, and releases stay in `bundles-v2/` and `trees-v2/`. Delete
  the directory, or parts of it, while no test runs; it is rebuilt on demand. `extracted/`, left by older versions, is no
  longer used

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
