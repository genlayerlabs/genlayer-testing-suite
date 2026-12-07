# v0.1.0
# { "Depends": "py-genlayer:latest" }

import genlayer as gl


class CrossCaller(gl.contract.Contract):
    def __init__(self):
        pass

    @gl.public.view
    def read_storage(self, target: str) -> str:
        return gl.contract.get_at(gl.Address(target)).view().get_storage()

    @gl.public.view
    def fail(self) -> None:
        raise gl.vm.UserError("callee refused")

    @gl.public.view
    def relay_fail(self, target: str) -> str:
        try:
            gl.contract.get_at(gl.Address(target)).view().fail()
        except gl.vm.UserError as e:
            return f"user error: {e.data}"
        return "no error"

    @gl.public.view
    def relay_vm_error(self, target: str) -> str:
        result = (
            gl.contract.get_at(gl.Address(target))
            .view(catch_vm_error=True)
            .get_storage()
        )
        return f"vm error: {result.message}"

    @gl.public.view
    def crash(self) -> str:
        return {}["missing"]

    @gl.public.view
    def relay_crash(self, target: str) -> str:
        # A callee VM error aborts the caller unless it opts in with catch_vm_error
        try:
            gl.contract.get_at(gl.Address(target)).view().crash()
        except Exception:
            return "swallowed"
        return "no error"

    @gl.public.view
    def immediate(self) -> None:
        gl.vm.UserError.immediate("immediate refusal")

    @gl.public.view
    def relay_immediate(self, target: str) -> str:
        try:
            gl.contract.get_at(gl.Address(target)).view().immediate()
        except gl.vm.UserError as e:
            return f"user error: {e.data}"
        return "no error"

    @gl.public.view
    def ask_llm(self) -> str:
        return gl.eq_principle.strict_eq(lambda: gl.nondet.exec_prompt("unmocked"))

    @gl.public.view
    def relay_ask_llm(self, target: str) -> str:
        try:
            result = (
                gl.contract.get_at(gl.Address(target))
                .view(catch_vm_error=True)
                .ask_llm()
            )
        except Exception:
            return "swallowed"
        return f"returned: {result}"
