"""
Integration tests for the direct Python test runner.

Tests the full flow of:
- VMContext activation
- Contract loading with SDK versioning
- Storage operations
- Prank/snapshot/revert
- Mock web/LLM
"""

import hashlib
import os
import re
import sys
import warnings
from pathlib import Path

import pytest

from gltest.direct import VMContext, create_address, deploy_contract
from gltest.direct.wasi_mock import ContractRollback

# Path to example contracts
CONTRACTS_DIR = Path(__file__).parent.parent / "examples" / "contracts"

IMMEDIATE_CONTRACT = """# { "Depends": "py-genlayer:latest" }
import genlayer as gl


class Immediate(gl.contract.Contract):
    def __init__(self):
        pass

    @gl.public.write
    def refuse(self) -> None:
        gl.vm.UserError.immediate({"code": 7})
"""

PROMPT_CONTRACT = """# { "Depends": "py-genlayer:latest" }
import genlayer as gl


class Prompts(gl.contract.Contract):
    def __init__(self):
        pass

    @gl.public.write
    def ask(self) -> list:
        def leader():
            return [
                gl.nondet.exec_prompt("json score", response_format="json"),
                gl.nondet.exec_prompt("text score"),
            ]

        return gl.eq_principle.strict_eq(leader)
"""


class TestVMContext:
    """Tests for VMContext basics."""

    def test_vm_context_creation(self):
        """VMContext can be created with default values."""
        vm = VMContext()
        assert vm._value == 0
        assert vm._chain_id == 1

    def test_sender_property(self):
        """Sender can be set and read."""
        vm = VMContext()
        alice = create_address("alice")
        vm.sender = alice
        assert vm.sender == alice

    def test_prank_context_manager(self):
        """Prank temporarily changes sender."""
        vm = VMContext()
        alice = create_address("alice")
        bob = create_address("bob")

        vm.sender = alice
        assert vm.sender == alice

        with vm.prank(bob):
            assert vm.sender == bob

        assert vm.sender == alice

    def test_prank_start_stop(self):
        """startPrank/stopPrank work correctly."""
        vm = VMContext()
        alice = create_address("alice")
        bob = create_address("bob")

        vm.sender = alice
        vm.startPrank(bob)
        assert vm.sender == bob

        vm.stopPrank()
        assert vm.sender == alice

    def test_stop_prank_without_active_raises(self):
        """stopPrank raises when no active prank."""
        vm = VMContext()
        with pytest.raises(RuntimeError, match="No active prank"):
            vm.stopPrank()


class TestStorage:
    """Tests for in-memory storage."""

    def test_storage_read_write(self):
        """Storage read/write works."""
        vm = VMContext()
        slot_id = b"\x00" * 32

        slot = vm._storage.get_store_slot(slot_id)
        slot.write(0, b"hello")
        assert slot.read(0, 5) == b"hello"

    def test_storage_indirect_slot(self):
        """Indirect slots work for nested storage."""
        vm = VMContext()
        slot_id = b"\x00" * 32

        slot = vm._storage.get_store_slot(slot_id)
        indirect = slot.indirect(0)

        indirect.write(0, b"nested")
        assert indirect.read(0, 6) == b"nested"

        # Original slot unaffected
        assert slot.read(0, 6) == b"\x00" * 6


class TestSnapshots:
    """Tests for snapshot/revert functionality."""

    def test_snapshot_revert(self):
        """Snapshot and revert restore storage state."""
        vm = VMContext()
        slot_id = b"\x00" * 32

        slot = vm._storage.get_store_slot(slot_id)
        slot.write(0, b"before")

        snap_id = vm.snapshot()

        slot.write(0, b"after!")
        assert slot.read(0, 6) == b"after!"

        vm.revert(snap_id)

        # Need to get slot again after revert
        slot = vm._storage.get_store_slot(slot_id)
        assert slot.read(0, 6) == b"before"

    def test_snapshot_preserves_balances(self):
        """Snapshots include balances."""
        vm = VMContext()
        alice = create_address("alice")

        vm.deal(alice, 1000)
        snap_id = vm.snapshot()

        vm.deal(alice, 500)
        assert vm._balances[vm._to_bytes(alice)] == 500

        vm.revert(snap_id)
        assert vm._balances[vm._to_bytes(alice)] == 1000

    def test_revert_invalid_snapshot_raises(self):
        """Revert with invalid ID raises."""
        vm = VMContext()
        with pytest.raises(ValueError, match="Snapshot 999 not found"):
            vm.revert(999)


class TestMocking:
    """Tests for web/LLM mocking."""

    def test_web_mock_registration(self):
        """Web mocks can be registered and matched."""
        vm = VMContext()
        vm.mock_web(
            r"api\.example\.com/price", {"status": 200, "body": '{"price": 42000}'}
        )

        result = vm._match_web_mock("https://api.example.com/price/btc")
        assert result is not None
        assert result.get("status") == 200

    def test_web_mock_no_match_returns_none(self):
        """Unmatched web requests return None."""
        vm = VMContext()
        result = vm._match_web_mock("https://unknown.com/api")
        assert result is None

    def test_empty_web_mock_answers_with_defaults(self):
        """An empty mock still matches and answers 200 with an empty body."""
        from gltest.direct.wasi_mock import _handle_web_request

        vm = VMContext()
        vm.mock_web(r"example\.com", {})

        result = _handle_web_request(vm, {"url": "https://example.com"})
        assert result == {
            "ok": {"response": {"status": 200, "headers": {}, "body": b""}}
        }

    def test_llm_mock_registration(self):
        """LLM mocks can be registered and matched."""
        vm = VMContext()
        vm.mock_llm(r"classify.*tweet", "positive")

        result = vm._match_llm_mock("Please classify this tweet: Hello world")
        assert result == "positive"

    def test_clear_mocks(self):
        """clear_mocks removes all registered mocks."""
        vm = VMContext()
        vm.mock_web(r".*", {"status": 200})
        vm.mock_llm(r".*", "response")

        vm.clear_mocks()

        assert vm._match_web_mock("any") is None
        assert vm._match_llm_mock("any") is None

    @pytest.mark.parametrize("response_format", ["json", "text"])
    @pytest.mark.parametrize(
        ("mock", "answer"),
        [
            ('{"score": 1}', '{"score": 1}'),
            ("42", "42"),
            # glsim installs JSON-RPC mocks, which may be parsed JSON values
            ({"score": 1}, '{"score": 1}'),
        ],
    )
    def test_llm_mock_answers_with_text(self, response_format, mock, answer):
        """GenVM hands the SDK the model's text, which it parses in JSON mode."""
        from gltest.direct.wasi_mock import _handle_llm_request

        vm = VMContext()
        vm._llm_mocks.append((re.compile(".*"), mock))

        result = _handle_llm_request(
            vm, {"prompt": "rate", "response_format": response_format}
        )
        assert result == {"ok": answer}

    def test_llm_mocks_reach_exec_prompt(self, direct_vm, direct_deploy, tmp_path):
        """JSON-mode prompts get the parsed mock, text-mode ones the raw text."""
        contract = tmp_path / "prompts.py"
        contract.write_text(PROMPT_CONTRACT)
        direct_vm.mock_llm(r"^json", '{"score": 7}')
        direct_vm.mock_llm(r"^text", '{"score": 7}')

        prompts = direct_deploy(str(contract))

        assert prompts.ask() == [{"score": 7}, '{"score": 7}']


class TestExpectRevert:
    """Tests for expect_revert functionality."""

    def test_expect_revert_catches_rollback(self):
        """expect_revert catches ContractRollback."""
        vm = VMContext()

        with vm.expect_revert():
            raise ContractRollback("Test error")

    def test_expect_revert_with_message(self):
        """expect_revert can match message."""
        vm = VMContext()

        with vm.expect_revert("Test error"):
            raise ContractRollback("Test error occurred")

    def test_immediate_user_error_reverts(self, direct_vm, direct_deploy, tmp_path):
        """gl.vm.UserError.immediate ends the call with its data as a user error."""
        contract = tmp_path / "immediate.py"
        contract.write_text(IMMEDIATE_CONTRACT)
        immediate = direct_deploy(str(contract))

        with pytest.raises(ContractRollback) as info:
            immediate.refuse()
        assert info.value.data == {"code": 7}
        with direct_vm.expect_revert("7"):
            immediate.refuse()

    def test_expect_revert_fails_if_no_revert(self):
        """expect_revert fails if call succeeds."""
        vm = VMContext()

        with (
            pytest.raises(AssertionError, match="Expected revert"),
            vm.expect_revert(),
        ):
            pass  # No revert

    def test_expect_revert_wrong_message(self):
        """expect_revert fails if message doesn't match."""
        vm = VMContext()

        with (
            pytest.raises(AssertionError, match="Expected revert with message"),
            vm.expect_revert("expected message"),
        ):
            raise ContractRollback("different message")


class TestActivation:
    """Tests for VM activation context."""

    def test_activate_context(self):
        """VM activation injects WASI mock."""
        import sys

        vm = VMContext()

        with vm.activate():
            assert "_genlayer_wasi" in sys.modules

        # Cleaned up after
        assert "_genlayer_wasi" not in sys.modules


class TestAddressCreation:
    """Tests for address creation helpers."""

    def test_create_address_deterministic(self):
        """Same seed creates same address."""
        addr1 = create_address("alice")
        addr2 = create_address("alice")
        assert addr1 == addr2

    def test_create_address_different_seeds(self):
        """Different seeds create different addresses."""
        alice = create_address("alice")
        bob = create_address("bob")
        assert alice != bob


class TestNondetRestrictions:
    """Tests that cross-contract calls are forbidden inside nondet context.

    GenVM raises SystemError: 6 (forbidden) when contract code attempts
    cross-contract calls (EmitInternalDeployMessage, CallContract,
    EmitInternalMessage) inside
    eq_principle/run_nondet. These tests verify gltest enforces the same
    restriction in direct mode.
    """

    def test_call_contract_forbidden_in_nondet(self, direct_vm, direct_deploy):
        """CallContract inside run_nondet raises RuntimeError."""
        # Deploy contract to get SDK loaded and run_nondet patched
        direct_deploy(str(CONTRACTS_DIR / "storage.py"), "v")

        # SDK is on sys.path once a contract is deployed
        import genlayer.vm as gl_vm  # pyright: ignore[reportMissingImports]
        from genlayer import calldata  # pyright: ignore[reportMissingImports]

        from gltest.direct import wasi_mock

        def bad_leader():
            request = {
                "CallContract": {
                    "address": b"\x00" * 20,
                    "calldata": {"method": "foo", "args": [], "kwargs": {}},
                }
            }
            wasi_mock.gl_call(calldata.encode(request))
            return "should not reach"

        with pytest.raises(RuntimeError, match=r"Cross-contract call.*forbidden"):
            gl_vm.run_nondet(bad_leader, lambda r: True)

    def test_deploy_contract_forbidden_in_nondet(self, direct_vm, direct_deploy):
        """EmitInternalDeployMessage inside run_nondet raises RuntimeError."""
        direct_deploy(str(CONTRACTS_DIR / "storage.py"), "v")

        # SDK is on sys.path once a contract is deployed
        import genlayer.vm as gl_vm  # pyright: ignore[reportMissingImports]
        from genlayer import calldata  # pyright: ignore[reportMissingImports]

        from gltest.direct import wasi_mock

        def bad_leader():
            request = {"EmitInternalDeployMessage": {"code": b"pass", "calldata": {}}}
            wasi_mock.gl_call(calldata.encode(request))
            return "should not reach"

        with pytest.raises(RuntimeError, match=r"Cross-contract call.*forbidden"):
            gl_vm.run_nondet(bad_leader, lambda r: True)

    def test_post_message_forbidden_in_nondet(self, direct_vm, direct_deploy):
        """EmitInternalMessage inside run_nondet raises RuntimeError."""
        direct_deploy(str(CONTRACTS_DIR / "storage.py"), "v")

        # SDK is on sys.path once a contract is deployed
        import genlayer.vm as gl_vm  # pyright: ignore[reportMissingImports]
        from genlayer import calldata  # pyright: ignore[reportMissingImports]

        from gltest.direct import wasi_mock

        def bad_leader():
            request = {
                "EmitInternalMessage": {
                    "address": b"\x00" * 20,
                    "calldata": {"method": "bar", "args": []},
                }
            }
            wasi_mock.gl_call(calldata.encode(request))
            return "should not reach"

        with pytest.raises(RuntimeError, match=r"Cross-contract call.*forbidden"):
            gl_vm.run_nondet(bad_leader, lambda r: True)

    def test_non_cross_contract_ops_allowed_in_nondet(self, direct_vm, direct_deploy):
        """Trace and other non-cross-contract ops work inside run_nondet."""
        direct_deploy(str(CONTRACTS_DIR / "storage.py"), "v")

        # SDK is on sys.path once a contract is deployed
        import genlayer.vm as gl_vm  # pyright: ignore[reportMissingImports]
        from genlayer import calldata  # pyright: ignore[reportMissingImports]

        from gltest.direct import wasi_mock

        def good_leader():
            request = {"Trace": {"Message": "hello from nondet"}}
            wasi_mock.gl_call(calldata.encode(request))
            return "success"

        result = gl_vm.run_nondet(good_leader, lambda r: True)
        assert result == "success"

    def test_cross_contract_allowed_outside_nondet(self, direct_vm, direct_deploy):
        """Cross-contract calls outside run_nondet do not raise."""
        direct_deploy(str(CONTRACTS_DIR / "storage.py"), "v")

        # SDK is on sys.path once a contract is deployed
        from genlayer import calldata  # pyright: ignore[reportMissingImports]

        from gltest.direct import wasi_mock

        request = {
            "CallContract": {
                "address": b"\x00" * 20,
                "calldata": {"method": "foo", "args": [], "kwargs": {}},
            }
        }
        # No hook → returns failure fd, but no RuntimeError
        result = wasi_mock.gl_call(calldata.encode(request))
        assert result == 2**32 - 1

    def test_flag_cleared_after_nondet_exception(self, direct_vm, direct_deploy):
        """_in_nondet flag is cleared even when leader_fn raises."""
        direct_deploy(str(CONTRACTS_DIR / "storage.py"), "v")

        # SDK is on sys.path once a contract is deployed
        import genlayer.vm as gl_vm  # pyright: ignore[reportMissingImports]
        from genlayer import calldata  # pyright: ignore[reportMissingImports]

        from gltest.direct import wasi_mock

        vm = wasi_mock.get_vm()

        def failing_leader():
            raise ValueError("intentional")

        with pytest.raises(ValueError, match="intentional"):
            gl_vm.run_nondet(failing_leader, lambda r: True)

        # Flag must be cleared after exception
        assert not vm._in_nondet

        # Cross-contract call should work now (outside nondet)
        request = {
            "CallContract": {
                "address": b"\x00" * 20,
                "calldata": {"method": "foo", "args": [], "kwargs": {}},
            }
        }
        result = wasi_mock.gl_call(calldata.encode(request))
        assert result == 2**32 - 1  # No hook, but no RuntimeError


class TestCheckPickling:
    """check_pickling validates run_nondet closures with the runner's cloudpickle."""

    def test_picklable_functions_do_not_warn(self, direct_vm, direct_deploy):
        direct_deploy(str(CONTRACTS_DIR / "storage.py"), "v")
        # SDK is on sys.path once a contract is deployed
        import genlayer.vm as gl_vm  # pyright: ignore[reportMissingImports]

        direct_vm.check_pickling = True
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            gl_vm.run_nondet(lambda: 1, lambda r: True)

        assert [str(w.message) for w in caught] == []

    def test_unpicklable_leader_warns(self, direct_vm, direct_deploy):
        direct_deploy(str(CONTRACTS_DIR / "storage.py"), "v")
        # SDK is on sys.path once a contract is deployed
        import genlayer.vm as gl_vm  # pyright: ignore[reportMissingImports]

        hasher = hashlib.sha256()
        direct_vm.check_pickling = True
        with pytest.warns(RuntimeWarning, match="leader_fn is not picklable"):
            gl_vm.run_nondet(lambda: hasher.digest(), lambda r: True)


class TestDeployIsolation:
    """Deploys leave process state as they found it."""

    def test_stdin_restored_after_a_second_deploy(self):
        before = os.fstat(0)
        vm = VMContext()
        vm.sender = create_address("default_sender")

        with vm.activate():
            deploy_contract(CONTRACTS_DIR / "storage.py", vm, "v")
            # The SDK allows one contract per activation, after the message is injected
            with pytest.raises(ImportError, match="only one contract"):
                deploy_contract(CONTRACTS_DIR / "user_storage.py", vm)

        after = os.fstat(0)
        assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)

    def test_import_error_in_constructor_runs_it_once(self, direct_deploy, tmp_path):
        contract = tmp_path / "failing_init.py"
        contract.write_text(
            '# { "Depends": "py-genlayer:latest" }\n'
            "import genlayer as gl\n"
            "INIT_CALLS = []\n"
            "class FailingInit(gl.contract.Contract):\n"
            "    value: str\n"
            "    def __init__(self):\n"
            "        INIT_CALLS.append(1)\n"
            "        import _gltest_missing_module\n"
        )

        with pytest.raises(ImportError, match="_gltest_missing_module"):
            direct_deploy(str(contract))

        assert sys.modules["_contract_failing_init"].INIT_CALLS == [1]
