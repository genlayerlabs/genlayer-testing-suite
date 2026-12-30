# glsim — Lightweight GenLayer Simulator

A single-process Python server that speaks the same JSON-RPC protocol as GenLayer Studio localnet. Drop-in replacement for local development — no Docker, no WASM, starts in ~1 second.

## Quick Start

```bash
# Install with sim extras
pip install genlayer-test[sim]

# Start the server
glsim

# Or with options
glsim --port 4000 --verbose
```

The server runs at `http://127.0.0.1:4000/api` with health check at `/health`.

## Using with Your App

### 1. Configure your `gltest.config.yaml`

Point your localnet URL to glsim:

```yaml
networks:
  default: localnet
  localnet:
    url: "http://127.0.0.1:4000/api"
    leader_only: false

paths:
  contracts: "intelligent-contracts"
```

### 2. Start glsim

```bash
glsim --port 4000
```

### 3. Run your app or tests

glsim implements the same RPCs that the GenLayer SDK (`genlayer-py`) expects. Your app's `GenLayerClient` talks to glsim exactly as it would to Studio.

```python
from genlayer_py.client import GenLayerClient

# Works identically against glsim or Studio
client = GenLayerClient(chain=localnet)
```

## Supported RPCs

### SDK-compatible (drop-in for GenLayer Studio)

| RPC Method | Description |
|---|---|
| `eth_sendRawTransaction` | Deploy or call contracts via signed transactions |
| `eth_getTransactionReceipt` | Ethereum-style receipt with NewTransaction event log |
| `eth_getTransactionByHash` | Full transaction data with consensus_data, leader_receipt |
| `gen_call` | Read-only contract calls |
| `gen_getContractSchema` | Schema for deployed contract |
| `gen_getContractSchemaForCode` | Schema from source code |
| `eth_chainId` | Returns `0xeec7` by default (configurable via `--chain-id`) |
| `eth_blockNumber` | Current block number |
| `eth_getBlockByNumber` | Block lookup used by wallet fee preparation flows |
| `eth_getBalance` | Account balance |
| `eth_getTransactionCount` | Account nonce |
| `eth_gasPrice` / `eth_estimateGas` | Gas stubs (returns 0) |

Fee-aware v0.6 `addTransaction(AddTransactionParams)` calls are decoded by
`eth_sendRawTransaction`. Transaction lookups expose Studio-compatible
`value`, `fee_value`, fee distribution, message allocations, and transaction-side
`fee_accounting` budget/refund fields. GLSim intentionally does not model
validator reward distribution. SDK-format `sim_call` accepts the same `fees`
request object and returns `fee_accounting` under both the top-level response
and `genvm_result.fee_accounting`, so SDK fee-estimate-from-simulation helpers
can be tested against GLSim.

### Simulator-specific

| RPC Method | Description |
|---|---|
| `sim_deploy` | Deploy contract from source code (non-SDK path) |
| `sim_call` | Call contract method (non-SDK path) |
| `sim_read` | Read-only contract call (non-SDK path) |
| `sim_fundAccount` | Fund an account with tokens |
| `sim_getBalance` | Get account balance |
| `sim_getFeeConfig` | Studio-compatible gasless fee policy for SDK helpers |
| `sim_estimateTransactionFees` | Studio-compatible gasless fee preset from a simulated write |
| `sim_getContractSchema` | Get schema for deployed contract |
| `sim_createSnapshot` | Snapshot full state (for test fixtures) |
| `sim_restoreSnapshot` | Restore to a previous snapshot |

## Features

### Transaction Mocks via sim_config

Pass web and LLM mocks through `sim_config` in `eth_sendRawTransaction`:

```python
transaction_context = {
    "validators": [{
        "plugin_config": {
            # Mock web responses
            "mock_web_response": {
                "nondet_web_request": {
                    "https://api.example.com/data": {
                        "method": "GET",
                        "status": 200,
                        "body": '{"result": "mocked"}'
                    }
                }
            },
            # Mock LLM responses
            "mock_response": {
                "response": {
                    "some_prompt_key": "mocked LLM response"
                }
            }
        }
    }]
}

result = contract.my_method(args=[...]).transact(
    transaction_context=transaction_context
)
```

### ZIP Contract Packages

Multi-file contracts packaged as ZIP archives work out of the box. The standard layout is:

```
contract/
  __init__.py      # Entry point
  OtherModule.py   # Additional files
runner.json        # Dependencies
```

A version file beside `runner.json` names the GenVM version. Contracts that read sibling files via
`open("/contract/OtherModule.py")` work, as the runners map the package under `/contract/`, see
[GenVM Libraries](#genvm-libraries).

### Cross-Contract Calls

Contracts using `gl.contract.deploy()`, `gl.contract.get_at().view()`, and `gl.contract.get_at().emit()` work. glsim handles:
- **EmitInternalDeployMessage** — deploys child contract with isolated storage
- **CallContract** — calls method on deployed contract, returns result; as in GenVM, a callee user error reaches the caller as `gl.vm.UserError`, and a callee VM error aborts the caller unless it calls with `view(catch_vm_error=True)`
- **EmitInternalMessage** — fire-and-forget call (no return value)

### GenVM Libraries

Contracts run on the GenVM runners their `Depends` header names, downloaded from GitHub releases on first use and
cached at `~/.cache/gltest-direct/`, with their `runner.json` actions applied as GenVM applies them: the files they map,
such as a multi-file contract's `/contract/`, and the variables they set are what the contract sees. As in GenVM, a
contract that imports `genlayer_embeddings` must depend on `py-lib-genlayer-embeddings`, which brings its `VecDB` and the
`all-MiniLM-L6-v2` model; `SentenceTransformer` runs that model. `glsim --embeddings mock` replaces the model with
vectors derived from a hash of the text, for speed, see [Embeddings](../docs/direct-runner.md#embeddings). The
contract's version line picks the executor line, see
[Runners and SDK Versions](../docs/direct-runner.md#runners-and-sdk-versions)

### Snapshots

```python
# Save state
snapshot_id = client.provider.make_request("sim_createSnapshot", [])

# ... do some work ...

# Restore to saved state
client.provider.make_request("sim_restoreSnapshot", [snapshot_id])
```

Used by `load_fixture()` for test fixture caching.

### Consensus Simulation

glsim simulates one round of consensus: 1 leader + N validators with rotation on disagreement.

- **Leader** executes the contract method. Each `run_nondet` call captures `(result, leader_fn, validator_fn)`.
- **Validators** each run the captured `validator_fn(leader_result)` for every nondet call. If all return `True`, the validator agrees.
- **Majority vote**: if >50% agree, the transaction is FINALIZED. Otherwise, the leader rotates (re-executes from clean state).
- **Max rotations**: if no consensus after N rotations, the transaction is UNDETERMINED.

With mocks, validators always agree (deterministic). With live LLM/web, each validator may get different responses and disagree — surfacing consensus-related bugs during development.

```bash
# 5 validators, up to 3 rotations on disagreement
glsim --validators 5 --max-rotations 3

# Leader-only (no validation, fastest)
glsim --validators 1
```

## CLI Options

```
glsim [OPTIONS]

Options:
  --port PORT          RPC server port (default: 4000)
  --host HOST          Bind address (default: 127.0.0.1)
  --validators N       Number of validators (default: 5)
  --max-rotations N    Max leader rotations on disagreement (default: 3)
  --chain-id ID        Network/chain id reported by RPC (default: 61127)
  --llm-provider P     Default LLM provider, e.g. openai:gpt-4o
  --no-browser         Disable Playwright browser for web requests
  --embeddings MODE    real runs the embedding model, mock hashes the text
                       (default: $GLTEST_EMBEDDINGS, else real)
  --allow-origin URL   Website origin allowed to call glsim from a browser,
                       repeatable
  --verbose, -v        Verbose logging
```

### Browser Access

glsim runs contract code as your user, so `POST /api` only accepts browser requests from pages served on `localhost` and
from browser extensions such as wallets. To use it from a page hosted elsewhere, allow that origin explicitly, and only
if you trust everything served from it:

```bash
glsim --allow-origin https://app.example.com
```

Requests must be sent with `Content-Type: application/json`

## Prerequisites

Install the GLSim extra to get the HTTP server and runtime helpers:

```bash
pip install "genlayer-test[sim]"
```

The GenVM SDK artifacts are auto-downloaded on first contract deployment (~50MB, cached).

## Architecture

```
Client (GenLayerClient / web3.py)
  ↓ JSON-RPC over HTTP
glsim server (FastAPI + uvicorn)
  ↓
SimEngine (wraps gltest.direct)
  ├── Consensus (leader + N validators + rotation)
  ├── VMContext (cheatcodes, mocks)
  ├── InmemManager (per-contract storage)
  ├── Cross-contract hooks
  └── GenVM runners (files, environment, embedding models)
  ↓
StateStore (accounts, transactions, contracts)
```

Each contract gets isolated storage. The VM context persists across requests, enabling stateful interactions across multiple RPC calls.

## Differences from Studio

| | glsim | Studio |
|---|---|---|
| Startup | ~1 second | Minutes (Docker) |
| Execution | Native Python | WASM in GenVM |
| Consensus | 1 leader + N validators, rotation | Full protocol with appeals |
| Web requests | httpx / Playwright | GenVM sandbox |
| LLM requests | Direct API calls | GenVM sandbox |
| State | In-memory (lost on restart) | Persistent |
| Multi-validator | Simulated votes | Real consensus |

## Limitations

- **In-memory state**: All state is lost when glsim restarts. Use snapshots within a session.
- **No appeals**: Consensus runs one round (leader + validators + rotation) but no appeal mechanism.
- **Embedding speed**: `SentenceTransformer` runs the real model on the host, about 1.5 s to build once per process;
  `--embeddings mock` is faster, but similarity between its vectors carries no meaning.
- **VM error payloads**: a contract's VM error reads `<address>.<method>(): <exception>`, not GenVM's code, such as
  `invalid_contract ...` or `exit_code 1`. Errors from loading its runners carry the code first, as
  `invalid_contract major_mismatch: ...`.
- **Deterministic runners only**: `runner.json` is applied in deterministic mode, and nondeterministic blocks run with
  the same files and environment, where GenVM takes the `When` `!det` branches for them.
- **Cache growth**: see [Limitations](../docs/direct-runner.md#limitations) of direct mode.
- **No gas metering**: Gas-related RPCs return 0.
