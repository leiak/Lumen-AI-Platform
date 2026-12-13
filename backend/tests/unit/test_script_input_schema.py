"""Script skill 入参 schema 推导的回归测试。

背景:script 类技能如果 ``type_config.input_schema`` 没写,以前只能给模型
一个占位字段 ``data``。模型照着 schema 把参数全塞进 ``data`` → 脚本收到
``main(data={...})`` → TypeError。现在改成从脚本 ``main()`` 的签名反推
真实参数名。

这些测试不碰 DB(用鸭子类型的 skill 对象),纯函数级。
"""
from typing import Any, Dict

import pytest

from lumen_services.skill_executors.script import ScriptExecutor
from lumen_services.skill_executors.script_schema import (
    derive_input_schema,
    main_accepts_param,
    unwrap_placeholder_data,
)


class _FakeSkill:
    """鸭子类型的 SkillMarketplace(ScriptExecutor 只用到这几个字段)。"""

    def __init__(self, skill_id: int, code: str, name: str = "test-script"):
        self.id = skill_id
        self.name = name
        self.description = "run a script"
        self.type = "script"
        self.content = None
        self.type_config: Dict[str, Any] = {"code": code, "timeout": 5}


def _tool(code: str):
    return ScriptExecutor().to_langchain_tool(_FakeSkill(903, code), tenant_id=1)


# ---------------------------------------------------------------------------
# schema 推导
# ---------------------------------------------------------------------------

def test_derive_schema_from_main_signature():
    schema = derive_input_schema("def main(x: int, y: str = 'a'): return x")
    assert schema is not None
    assert schema["properties"]["x"]["type"] == "integer"
    assert schema["properties"]["y"]["type"] == "string"
    assert schema["required"] == ["x"]
    assert schema["defaults"]["y"] == "a"


def test_derive_schema_unannotated_param_has_no_type():
    """没写注解 → 不限类型(标成 string 会把模型带偏)。"""
    schema = derive_input_schema("def main(x): return x")
    assert schema is not None
    assert "type" not in schema["properties"]["x"]


def test_derive_schema_returns_none_without_main():
    assert derive_input_schema("def helper(x): return x") is None


def test_derive_schema_returns_none_for_varargs():
    assert derive_input_schema("def main(*args): return 1") is None


def test_derive_schema_returns_none_for_broken_code():
    assert derive_input_schema("def main(:") is None


def test_main_accepts_param():
    assert main_accepts_param("def main(data): return data", "data") is True
    assert main_accepts_param("def main(x): return x", "data") is False
    assert main_accepts_param("not python at all(", "data") is False


# ---------------------------------------------------------------------------
# 占位 data 包装
# ---------------------------------------------------------------------------

def test_unwrap_placeholder_data_when_main_has_no_data_param():
    assert unwrap_placeholder_data("def main(x): return x", {"data": {"x": 5}}) == {"x": 5}


def test_unwrap_placeholder_data_keeps_real_data_param():
    payload = {"data": {"x": 5}}
    assert unwrap_placeholder_data("def main(data): return data", payload) == payload


def test_unwrap_placeholder_data_ignores_other_shapes():
    assert unwrap_placeholder_data("def main(x): return x", {"x": 5}) == {"x": 5}
    assert unwrap_placeholder_data("def main(x): return x", {"data": 5}) == {"data": 5}


# ---------------------------------------------------------------------------
# 工具本身
# ---------------------------------------------------------------------------

def test_tool_schema_exposes_real_params_not_placeholder():
    """没写 input_schema 时,模型看到的 schema 应该是真实参数名。"""
    tool = _tool("def main(x: int): return x")
    assert "x" in tool.args
    # 旧的占位字段不能再出现 —— 模型会照着它把参数塞进 data
    assert "data" not in tool.args


def test_tool_run_flat_args():
    tool = _tool("def main(x: int): return x * 3")
    assert tool.run({"x": 7}) == 21


def test_tool_run_nested_data_args_is_unwrapped():
    """模型不照 schema 调、把参数塞进 data 时,也要能跑通。"""
    tool = _tool("def main(x: int): return x * 3")
    assert tool.run({"data": {"x": 7}}) == 21


def test_tool_keeps_python_default_for_omitted_optional_param():
    """没传的可选参数要用脚本自己的默认值,不能用 None 覆盖掉。"""
    tool = _tool("def main(x: int, y: str = 'a'): return f'{x}-{y}'")
    assert tool.run({"x": 3}) == "3-a"


def test_tool_with_explicit_input_schema_still_works():
    skill = _FakeSkill(904, "def main(x: int): return x")
    skill.type_config = {
        "code": "def main(x: int): return x + 1",
        "timeout": 5,
        "input_schema": {
            "type": "object",
            "properties": {"x": {"type": "integer", "description": "x"}},
            "required": ["x"],
        },
    }
    tool = ScriptExecutor().to_langchain_tool(skill, tenant_id=1)
    assert tool is not None
    assert tool.run({"x": 1}) == 2


@pytest.mark.parametrize("bad_type", ["integer", "object", "array"])
def test_explicit_input_schema_json_types_map_to_python(bad_type):
    """JSON Schema 类型名(integer/object/...)必须映射到 Python 类型,
    直接塞给 create_model 会抛 PydanticUndefinedAnnotation。"""
    skill = _FakeSkill(905, "def main(x): return x")
    skill.type_config = {
        "code": "def main(x): return x",
        "timeout": 5,
        "input_schema": {
            "type": "object",
            "properties": {"x": {"type": bad_type, "description": "x"}},
        },
    }
    tool = ScriptExecutor().to_langchain_tool(skill, tenant_id=1)
    assert tool is not None
