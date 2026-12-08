"""runner.json actions, against the v0.4 executor's runners/actions.rs and
rt/supervisor/actions.rs."""

import json
from pathlib import Path

import pytest

from gltest.direct import runners
from gltest.direct.runners import (
    INVALID_CONTRACT,
    MALFORMED,
    NOT_UTF8_TEXT,
    OUT_OF_MEMORY,
    RUNNER_ABSENT,
    AddEnv,
    Archive,
    Depends,
    Env,
    LinkWasm,
    MapFile,
    RunnerError,
    Seq,
    SetArgs,
    StartWasm,
    When,
    With,
)


def _archive(runner_id: str, action: object, **files: bytes) -> Archive:
    return Archive(runner_id, {"runner.json": json.dumps(action).encode(), **files})


def _resolver(*archives: Archive) -> runners.Resolver:
    by_id = {a.id: a for a in archives}

    def resolve(runner_id: str) -> Archive:
        try:
            return by_id[runner_id]
        except KeyError:
            raise RunnerError(
                MALFORMED, f"runner `{runner_id}` is not installed"
            ) from None

    return resolve


def _start(action: object) -> dict:
    return {"Seq": [action, {"StartWasm": "main.wasm"}]}


def _interpret(action: object, *deps: Archive, **files: bytes) -> runners.Plan:
    top = _archive("contract", _start(action), **{"main.wasm": b"", **files})
    return runners.interpret(top, _resolver(*deps))


class TestParse:
    def test_every_action_parses(self):
        action = runners.parse_runner_json(
            json.dumps(
                {
                    "Seq": [
                        {"MapFile": {"file": "a", "to": "/b"}},
                        {"AddEnv": {"name": "N", "val": "v"}},
                        {"SetArgs": ["py", "-u"]},
                        {"Depends": "x:y"},
                        {"LinkWasm": "l.wasm"},
                        {"When": {"cond": "!det", "action": {"StartWasm": "n.wasm"}}},
                        {"With": {"runner": "contract", "action": {"StartWasm": "s"}}},
                    ]
                }
            )
        )
        assert action == Seq(
            (
                MapFile(to="/b", file="a"),
                AddEnv(name="N", val="v"),
                SetArgs(("py", "-u")),
                Depends("x:y"),
                LinkWasm("l.wasm"),
                When(cond="!det", action=StartWasm("n.wasm")),
                With(runner="contract", action=StartWasm("s")),
            )
        )

    def test_struct_variant_as_sequence(self):
        # serde derives visit_seq for struct variants too
        assert runners.parse_runner_json('{"MapFile": ["/to", "from"]}') == MapFile(
            to="/to", file="from"
        )

    def test_top_level_schema_annotation_is_accepted(self):
        text = '{"StartWasm":"main.wasm","$schema":"https://example.com/s.json"}'
        assert runners.parse_runner_json(text) == StartWasm("main.wasm")

    @pytest.mark.parametrize(
        ("text", "names"),
        [
            # stray_action_field_is_a_malformed_runner_error
            ('{"MapFile":{"file":"a","to":"/b","destination":"/c"}}', "destination"),
            # duplicate_action_payload_field_is_rejected
            (
                '{"MapFile":{"file":"a","file":"b","to":"/contract.py"}}',
                "duplicate field `file`",
            ),
            # duplicate_schema_annotation_is_rejected
            (
                '{"$schema":"a","$schema":"b","StartWasm":"main.wasm"}',
                "$schema",
            ),
            # a_second_top_level_action_is_rejected
            ('{"StartWasm":"main.wasm","LinkWasm":"other.wasm"}', "LinkWasm"),
            # nested_schema_annotation_is_rejected
            ('{"Seq":[{"$schema":"a","StartWasm":"main.wasm"}]}', "unexpected field"),
            # old_nondet_spelling_is_rejected
            ('{"When":{"cond":"nondet","action":{"StartWasm":"m"}}}', "nondet"),
            ('{"Nope": 1}', "unknown variant `Nope`"),
            ('{"MapFile": {"file": "a"}}', "missing field `to`"),
            ('{"MapFile": ["/to"]}', "invalid length"),
            ('{"SetArgs": [1]}', "expected a string"),
            ('{"Depends": "\\ud800"}', "surrogate"),
            ("{}", "empty object"),
            ("[]", "expected a runner.json object"),
            ("{", "Expecting"),
        ],
    )
    def test_malformed(self, text, names):
        with pytest.raises(RunnerError) as error:
            runners.parse_runner_json(text)
        assert error.value.code == MALFORMED
        assert names in error.value.message

    def test_nul_in_any_action_string_is_rejected(self):
        for action in (
            {"MapFile": {"file": "a\u0000", "to": "/b"}},
            {"AddEnv": {"name": "N", "val": "\u0000"}},
            {"SetArgs": ["\u0000"]},
            {"Depends": "\u0000"},
            {"LinkWasm": "\u0000"},
            {"StartWasm": "\u0000"},
            {"With": {"runner": "\u0000", "action": {"StartWasm": "s"}}},
        ):
            with pytest.raises(RunnerError, match="nul byte"):
                runners.parse_runner_json(json.dumps(action))

    @staticmethod
    def _nested(depth: int) -> dict:
        action: dict = {"StartWasm": "s"}
        for _ in range(depth):
            action = {"Seq": [action]}
        return action

    def test_action_depth_limit(self):
        # 63 Seqs nest 127 JSON containers, the most serde_json accepts
        runners.validate(runners._action(runners._Object([("StartWasm", "s")])))
        runners.parse_runner_json(json.dumps(self._nested(63)))
        with pytest.raises(RunnerError, match="recursion limit"):
            runners.parse_runner_json(json.dumps(self._nested(64)))

        deep: runners.Action = StartWasm("s")
        for _ in range(runners.INIT_ACTION_DEPTH - 1):
            deep = Seq((deep,))
        runners.validate(deep)
        with pytest.raises(RunnerError, match="depth limit"):
            runners.validate(Seq((deep,)))


class TestRunnerId:
    @pytest.mark.parametrize(
        "runner_id",
        ["contract", "py-genlayer:abc", "py_lib:a-b_c=", "x:latest"],
    )
    def test_accepted(self, runner_id):
        runners.check_runner_id(runner_id)

    @pytest.mark.parametrize(
        "runner_id",
        ["nohash", ":hash", "name:", "contract:abc", "chain2", "a b:c", "a:b:c"],
    )
    def test_malformed(self, runner_id):
        with pytest.raises(RunnerError, match="expected format"):
            runners.check_runner_id(runner_id)

    def test_custom_is_never_loaded(self):
        with pytest.raises(RunnerError, match="not loaded"):
            runners.check_runner_id("custom:abc")

    def test_chain_is_unsupported(self):
        with pytest.raises(NotImplementedError, match="chain storage"):
            runners.check_runner_id("chain:0x" + "00" * 20)


class TestAddEnv:
    def test_expands_earlier_variables(self):
        env = Env()
        env.set_patching("A", "x")
        env.set_patching("B", "${A}:${A}:${ENV[MISSING]}")
        assert env.vars == {"A": "x", "B": "x:x:"}

    def test_expansion_is_single_pass(self):
        env = Env()
        env.vars["x"] = "${x}"
        env.set_patching("y", "${x}")
        assert env.vars["y"] == "${x}"

    def test_bounds_expansion_before_visiting_later_variables(self):
        # add_env_bounds_expansion_before_visiting_later_variables
        env = Env()
        value = "x" * runners.ENV_VALUE_LEN
        env.set_patching("", value)
        for template in ["${}${}", "${}${}${missing}"]:
            with pytest.raises(RunnerError, match="limit") as error:
                env.set_patching("result", template)
            assert error.value.code == MALFORMED
            assert "result" not in env.vars
        env.set_patching("result", "${}")
        assert env.vars["result"] == value

    def test_limit_counts_utf8_bytes(self):
        env = Env()
        env.set_patching("e", "é" * (runners.ENV_VALUE_LEN // 2))
        with pytest.raises(RunnerError, match="limit"):
            env.set_patching("f", "${e}x")

    @pytest.mark.parametrize(
        "template", ["x" * (runners.ENV_VALUE_LEN + 1), "${missing}"]
    )
    def test_expansion_errors_identify_the_variable(self, template):
        # add_env_expansion_errors_identify_the_variable
        with pytest.raises(RunnerError, match="MY_ENV"):
            Env().set_patching("MY_ENV", template)

    @pytest.mark.parametrize(
        "template", ["x" * (runners.ENV_VALUE_LEN + 1), "${missing}", "\0"]
    )
    def test_preserves_literal_limit_unknown_and_nul_checks(self, template):
        # add_env_preserves_literal_limit_unknown_and_nul_checks
        env = Env()
        with pytest.raises(RunnerError) as error:
            env.set_patching("result", template)
        assert error.value.code == MALFORMED
        assert "result" not in env.vars

    @pytest.mark.parametrize(
        "name", ["a=b", "a b", "a\tb", "é", "a\x7f", "x" * (runners.ENV_NAME_LEN + 1)]
    )
    def test_rejects_names(self, name):
        with pytest.raises(RunnerError) as error:
            Env().set_patching(name, "v")
        assert error.value.code == MALFORMED

    def test_name_at_the_length_limit(self):
        Env().set_patching("x" * runners.ENV_NAME_LEN, "v")


class TestMapFile:
    def _files(self, plan: runners.Plan) -> dict[str, runners.Source]:
        return {path: mapped.source for path, mapped in plan.files().items()}

    def test_maps_a_file(self):
        plan = _interpret(
            {"MapFile": {"file": "a.py", "to": "/x//./y.py"}}, **{"a.py": b"A"}
        )
        assert self._files(plan)["/x/y.py"] == b"A"

    def test_maps_a_directory(self):
        files = {"d/a": b"1", "d/sub/b": b"2", "dx": b"no", "e/c": b"no"}
        plan = _interpret({"MapFile": {"file": "d/", "to": "/t"}}, **files)
        mapped = self._files(plan)
        assert mapped["/t/a"] == b"1"
        assert mapped["/t/sub/b"] == b"2"
        assert "/t/x" not in mapped and "/t/c" not in mapped

    def test_maps_the_whole_archive(self):
        plan = _interpret({"MapFile": {"file": "/", "to": "/all/"}}, a=b"1")
        assert set(self._files(plan)) == {
            "/all/a",
            "/all/main.wasm",
            "/all/runner.json",
        }

    def test_later_mapping_replaces_a_file(self):
        plan = _interpret(
            {
                "Seq": [
                    {"MapFile": {"file": "a", "to": "/f"}},
                    {"MapFile": {"file": "b", "to": "/f"}},
                ]
            },
            a=b"1",
            b=b"2",
        )
        assert self._files(plan)["/f"] == b"2"

    def test_missing_file(self):
        with pytest.raises(RunnerError, match="no file a") as error:
            _interpret({"MapFile": {"file": "a", "to": "/f"}})
        assert error.value.code == MALFORMED

    def test_directory_without_files_maps_nothing(self):
        plan = _interpret({"MapFile": {"file": "none/", "to": "/f/"}})
        assert self._files(plan) == {}

    @pytest.mark.parametrize("to", ["/vm/x", "/./vm/secret", "vm", "/a/../b", "/a/.."])
    def test_forbidden_targets(self, to):
        # mapping_target_cannot_hide_vm_behind_dot_component, among others
        with pytest.raises(RunnerError, match="forbidden") as error:
            _interpret({"MapFile": {"file": "a", "to": to}}, a=b"")
        assert error.value.code == MALFORMED

    def test_directory_entries_are_checked_too(self):
        with pytest.raises(RunnerError, match="forbidden"):
            _interpret({"MapFile": {"file": "d/", "to": "/"}}, **{"d/vm/x": b""})

    @pytest.mark.parametrize(
        ("to", "match"),
        [
            ("/", "names no file"),
            ("/" + "a/" * (runners.VFS_PATH_COMPONENTS + 1), "components"),
            ("/" + "a" * runners.VFS_PATH_LEN, "bytes"),
        ],
    )
    def test_destination_limits(self, to, match):
        with pytest.raises(RunnerError, match=match) as error:
            _interpret({"MapFile": {"file": "a", "to": to}}, a=b"")
        assert error.value.code == MALFORMED

    @pytest.mark.parametrize(("first", "second"), [("/f", "/f/g"), ("/f/g", "/f")])
    def test_file_and_directory_conflict(self, first, second):
        with pytest.raises(RunnerError) as error:
            _interpret(
                {
                    "Seq": [
                        {"MapFile": {"file": "a", "to": first}},
                        {"MapFile": {"file": "a", "to": second}},
                    ]
                },
                a=b"",
            )
        assert error.value.code == INVALID_CONTRACT


class TestInterpret:
    def test_records_start_and_env(self):
        plan = _interpret(
            {
                "Seq": [
                    {"SetArgs": ["a"]},
                    {"SetArgs": ["py", "-u"]},
                    {"AddEnv": {"name": "K", "val": "v"}},
                    {"LinkWasm": "lib.wasm"},
                ]
            },
            **{"lib.wasm": b""},
        )
        assert plan.start == ("contract", "main.wasm")
        assert plan.env == {"K": "v"}

    def test_start_ends_the_actions(self):
        top = _archive(
            "contract",
            {"Seq": [{"StartWasm": "main.wasm"}, {"AddEnv": {"name": "K", "val": ""}}]},
            **{"main.wasm": b""},
        )
        assert runners.interpret(top, _resolver()).env == {}

    def test_start_inside_a_dependency_ends_everything(self):
        dep = _archive("dep:1", {"StartWasm": "w"}, w=b"")
        top = _archive(
            "contract",
            {"Seq": [{"Depends": "dep:1"}, {"AddEnv": {"name": "K", "val": ""}}]},
        )
        plan = runners.interpret(top, _resolver(dep))
        assert plan.start == ("dep:1", "w")
        assert plan.env == {}

    def test_never_starting_is_malformed(self):
        top = _archive("contract", {"Seq": []})
        with pytest.raises(RunnerError, match="never reach StartWasm") as error:
            runners.interpret(top, _resolver())
        assert error.value.code == MALFORMED

    @pytest.mark.parametrize("action", [{"StartWasm": "gone"}, {"LinkWasm": "gone"}])
    def test_wasm_must_exist(self, action):
        with pytest.raises(RunnerError, match="no file gone"):
            runners.interpret(_archive("contract", _start(action)), _resolver())

    @pytest.mark.parametrize(
        ("deterministic", "expected"), [(True, "det"), (False, "!det")]
    )
    def test_when_follows_the_mode(self, deterministic, expected):
        action = {
            "Seq": [
                {
                    "When": {
                        "cond": "det",
                        "action": {"AddEnv": {"name": "M", "val": "det"}},
                    }
                },
                {
                    "When": {
                        "cond": "!det",
                        "action": {"AddEnv": {"name": "M", "val": "!det"}},
                    }
                },
            ]
        }
        top = _archive("contract", _start(action), **{"main.wasm": b""})
        plan = runners.interpret(top, _resolver(), deterministic=deterministic)
        assert plan.env["M"] == expected

    def test_depends_applies_each_runner_once(self):
        lib = _archive("lib:1", {"AddEnv": {"name": "P", "val": "${P}x"}})
        app = _archive("app:1", {"Seq": [{"Depends": "lib:1"}, {"Depends": "lib:1"}]})
        top = _archive(
            "contract",
            {
                "Seq": [
                    {"AddEnv": {"name": "P", "val": ""}},
                    {"Depends": "app:1"},
                    {"Depends": "lib:1"},
                    {"StartWasm": "main.wasm"},
                ]
            },
            **{"main.wasm": b""},
        )
        plan = runners.interpret(top, _resolver(lib, app))
        assert plan.env["P"] == "x"

    def test_dependency_cycles_end(self):
        a = _archive(
            "a:1",
            {"Seq": [{"AddEnv": {"name": "P", "val": "${P}a"}}, {"Depends": "b:1"}]},
        )
        b = _archive(
            "b:1",
            {
                "Seq": [
                    {"AddEnv": {"name": "P", "val": "${P}b"}},
                    {"Depends": "a:1"},
                    {"Depends": "contract"},
                ]
            },
        )
        top = _archive(
            "contract",
            _start({"Seq": [{"AddEnv": {"name": "P", "val": ""}}, {"Depends": "a:1"}]}),
            **{"main.wasm": b""},
        )
        assert runners.interpret(top, _resolver(a, b)).env == {"P": "ab"}

    def test_dependency_files_and_contexts(self):
        dep = _archive(
            "dep:1",
            {
                "Seq": [
                    {"MapFile": {"file": "lib/", "to": "/libs/"}},
                    {"MapFile": {"file": "gone", "to": "/g"}},
                ]
            },
            **{"lib/m.py": b"m"},
        )
        top = _archive("contract", _start({"Depends": "dep:1"}), **{"main.wasm": b""})
        with pytest.raises(RunnerError, match=r"no file gone .*applying Depends dep:1"):
            runners.interpret(top, _resolver(dep))

        dep.files = {**dep.files, "gone": b"g"}
        plan = runners.interpret(top, _resolver(dep))
        files = plan.files()
        assert files["/libs/m.py"] == runners.Mapped(b"m", "dep:1")
        assert set(plan.files(without_runner="dep:1")) == set()

    def test_malformed_dependency_runner_json(self):
        dep = Archive("dep:1", {"runner.json": b"{"})
        top = _archive("contract", _start({"Depends": "dep:1"}), **{"main.wasm": b""})
        with pytest.raises(RunnerError, match=r"parsing runner\.json for runner dep:1"):
            runners.interpret(top, _resolver(dep))
        no_json = Archive("dep:1", {})
        with pytest.raises(RunnerError, match=r"no file runner\.json"):
            runners.interpret(top, _resolver(no_json))

    def test_with_scopes_files_to_another_runner(self):
        other = _archive("other:1", {"Seq": []}, f=b"other")
        top = _archive(
            "contract",
            _start(
                {
                    "Seq": [
                        {
                            "With": {
                                "runner": "other:1",
                                "action": {"MapFile": {"file": "f", "to": "/o"}},
                            }
                        },
                        {"MapFile": {"file": "f", "to": "/c"}},
                    ]
                }
            ),
            **{"main.wasm": b"", "f": b"mine"},
        )
        plan = runners.interpret(top, _resolver(other))
        files = plan.files()
        assert files["/o"] == runners.Mapped(b"other", "other:1")
        assert files["/c"] == runners.Mapped(b"mine", "contract")
        # With does not apply the runner's own actions
        assert plan.env == {}

    def test_with_contract_is_the_topmost_runner(self):
        lib = _archive(
            "lib:1",
            {
                "With": {
                    "runner": "contract",
                    "action": {"MapFile": {"file": "file", "to": "/contract.py"}},
                }
            },
        )
        top = _archive(
            "contract", _start({"Depends": "lib:1"}), file=b"src", **{"main.wasm": b""}
        )
        assert (
            runners.interpret(top, _resolver(lib)).files()["/contract.py"].source
            == b"src"
        )

    def test_unknown_runner(self):
        top = _archive("contract", _start({"Depends": "gone:1"}), **{"main.wasm": b""})
        with pytest.raises(RunnerError, match="not installed"):
            runners.interpret(top, _resolver())

    def test_runner_count_limit(self):
        deps = [_archive(f"d{i}:1", {"Seq": []}) for i in range(runners.MAX_RUNNERS)]
        top = _archive(
            "contract",
            _start({"Seq": [{"Depends": d.id} for d in deps[:-1]]}),
            **{"main.wasm": b""},
        )
        # The contract and MAX_RUNNERS - 1 dependencies
        runners.interpret(top, _resolver(*deps))
        top = _archive(
            "contract",
            _start({"Seq": [{"Depends": d.id} for d in deps]}),
            **{"main.wasm": b""},
        )
        with pytest.raises(RunnerError) as error:
            runners.interpret(top, _resolver(*deps))
        assert error.value.code == OUT_OF_MEMORY


class TestTextContract:
    def test_header_is_the_leading_comment_lines(self):
        code = b'# v0.4.0\n# { "Depends":\r\n#  "py-genlayer:x" }\nimport x\n# not header\n'
        archive = runners.text_contract_archive(code, Path("c.py"))
        assert archive.files["version"] == b" v0.4.0"
        assert archive.files["runner.json"] == b' { "Depends":  "py-genlayer:x" }'
        assert archive.files["file"] == Path("c.py")
        assert archive.actions() == Depends("py-genlayer:x")

    def test_first_line_without_version_is_header(self):
        archive = runners.text_contract_archive(b'// {"Depends": "a:b"}\n', b"")
        assert archive.files["version"] == runners.CURRENT_MAJOR_STR.encode()
        assert archive.actions() == Depends("a:b")

    def test_comment_under_header_is_part_of_it(self):
        archive = runners.text_contract_archive(
            b'# { "Depends": "py-genlayer:x" }\n# my contract\nexit(0)\n', b""
        )
        with pytest.raises(RunnerError, match=r"parsing runner\.json"):
            archive.actions()

    def test_no_header(self):
        with pytest.raises(RunnerError) as error:
            runners.text_contract_archive(b"import genlayer\n", b"")
        assert error.value.code == RUNNER_ABSENT

    def test_not_utf8(self):
        with pytest.raises(RunnerError) as error:
            runners.text_contract_archive(b"# \xff\n", b"")
        assert error.value.code == NOT_UTF8_TEXT


class TestSerdeQuirks:
    def test_unit_variant_as_a_map(self):
        text = '{"When": {"cond": {"!det": null}, "action": {"StartWasm": "s"}}}'
        assert runners.parse_runner_json(text) == When(
            cond="!det", action=StartWasm("s")
        )

    @pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
    def test_non_json_constants(self, constant):
        with pytest.raises(RunnerError, match="not JSON"):
            runners.parse_runner_json(f'{{"$schema": {constant}, "StartWasm": "s"}}')

    def test_unterminated_last_line_keeps_carriage_return(self):
        archive = runners.text_contract_archive(
            b'# v0.4.0\r\n# {"Depends": "a:b"}\r', b""
        )
        assert archive.files["runner.json"] == b' {"Depends": "a:b"}\r'
        assert archive.files["version"] == b" v0.4.0"

    def test_version_trims_like_rust(self):
        # \x1c is whitespace to Python's str.strip, not to Rust's trim
        archive = runners.text_contract_archive(
            b'#\x1cv0.4.0\n# {"Depends": "a:b"}\n', b""
        )
        assert archive.files["version"] == runners.CURRENT_MAJOR_STR.encode()
