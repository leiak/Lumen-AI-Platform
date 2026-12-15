"""Script skill executor — wraps ScriptSandbox as a LangChain tool."""
import builtins
from typing import Any, Dict, Optional
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator
from lumen_models.skill_marketplace import SkillMarketplace
from lumen_schemas.skill import ScriptTypeConfig
from lumen_services.skill_executors.base import BaseSkillExecutor
from lumen_core.sandbox.script_sandbox import ScriptSandbox
from lumen_core.skill_errors import SkillSecurityError, SkillTimeoutError, SkillExecutionError
from lumen_services.skill_executors.script_schema import (
    derive_input_schema,
    main_accepts_param,
    unwrap_placeholder_data as _unwrap_placeholder_data,
)

#: JSON Schema 类型 → Python 类型(create_model 的字段类型必须是 Python 类型,
#: 直接写 "integer" 会让 pydantic 报 PydanticUndefinedAnnotation)。
_JSON_TYPE_TO_PY = {
    "integer": int,
    "number": float,
    "string": str,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def _field_type(json_type: Optional[str]) -> Any:
    """JSON Schema 类型 → Python 类型;认不出来就返回 ``Any``(不限类型)。"""
    if not json_type:
        return Any
    return _JSON_TYPE_TO_PY.get(json_type, Any)


class ScriptExecutor(BaseSkillExecutor):
    type = "script"

    @staticmethod
    def _empty_input_model() -> "builtins.type[BaseModel]":
        """Pydantic model with extra='allow' so arbitrary kwargs pass through.

        The ``data: Optional[Dict[str, Any]] = None`` placeholder
        is critical: LangChain 1.0's ``StructuredTool._to_args_and_kwargs``
        treats an *empty* args_schema (``get_fields() == []``) as
        "no args" and drops the input dict on the floor. A single
        non-underscore placeholder field makes ``get_fields()`` return
        a non-empty list, so the input dict lands in ``**kwargs`` of
        the bound ``_run`` (see the ``def _run(input_data=None, **kwargs)``
        signature below).
        """
        class ScriptInput(BaseModel):
            model_config = ConfigDict(extra="allow")
            data: Optional[Dict[str, Any]] = None
        return ScriptInput

    @staticmethod
    def _unwraping_model(
        base: "builtins.type[BaseModel]",
        *,
        enabled: bool,
    ) -> "builtins.type[BaseModel]":
        """给推导出来的入参模型套一层"剥掉 data 包装"的前置校验。

        模型偶尔不照 schema 调,还是把参数整体塞进 ``data``。字段是必填时
        LangChain 会在进入 ``_run`` 之前就校验失败,所以要在 **校验之前**
        把壳剥掉 —— 靠 pydantic 的 ``mode="before"`` validator。

        脚本的 ``main()`` 真有 ``data`` 形参时不能剥,``enabled=False``。
        """
        if not enabled:
            return base

        class _Unwrapping(base):  # type: ignore[misc,valid-type]
            @model_validator(mode="before")
            @classmethod
            def _unwrap_data(cls, data: Any) -> Any:
                if (
                    isinstance(data, dict)
                    and set(data.keys()) == {"data"}
                    and isinstance(data.get("data"), dict)
                ):
                    return data["data"]
                return data

        return _Unwrapping

    @staticmethod
    def _build_input_model(cfg: ScriptTypeConfig) -> "builtins.type[BaseModel]":
        """造工具的入参模型。

        每个分支直接 ``return`` —— 同一个变量先赋一个类、再赋另一个类,
        mypy 会把第一次赋值看成隐式 type alias,然后报 "Cannot assign to a type"。
        """
        # Build dynamic Pydantic input schema for the tool.
        # When no input_schema is provided, use extra='allow' so Pydantic
        # does NOT strip arbitrary kwargs passed via tool.run({"x": 7}).
        if cfg.input_schema and "properties" in cfg.input_schema:
            fields: Dict[str, Any] = {}
            required = cfg.input_schema.get("required", [])
            for name, prop in cfg.input_schema["properties"].items():
                default = prop.get("default", None)
                fields[name] = (
                    _field_type(prop.get("type")),
                    Field(default=default, description=prop.get("description", "")),
                )
            return create_model("ScriptInput", **fields)

        # 没写 input_schema → 从脚本 main() 的签名反推一份。
        # 否则模型只能看到占位字段 `data`,会照着把所有参数塞进 data,
        # 脚本收到 main(data={...}) 直接 TypeError。
        derived = derive_input_schema(cfg.code)
        if derived and derived.get("properties"):
            derived_fields: Dict[str, Any] = {}
            required = derived.get("required", [])
            for name, prop in derived["properties"].items():
                if name in required:
                    default = ...
                else:
                    # 用脚本自己的默认值 —— 否则 LangChain 会用 None
                    # 覆盖掉 ``def main(x, y='a')`` 里的 'a'
                    default = derived.get("defaults", {}).get(name, None)
                # 没标注类型的形参 → 不限类型(标成 string 会把模型带偏)
                field_type = _field_type(prop.get("type"))
                derived_fields[name] = (
                    field_type,
                    Field(default=default, description=prop.get("description", "")),
                )
            return ScriptExecutor._unwraping_model(
                create_model("ScriptInput", **derived_fields),
                enabled=not main_accepts_param(cfg.code, "data"),
            )

        return ScriptExecutor._empty_input_model()

    def to_system_prompt(self, skill: SkillMarketplace) -> Optional[str]:
        return None

    def to_langchain_tool(
        self, skill: SkillMarketplace, tenant_id: int
    ) -> Optional[BaseTool]:
        cfg_dict = dict(skill.type_config) if skill.type_config else {}
        cfg = ScriptTypeConfig(**cfg_dict)

        input_model = self._build_input_model(cfg)

        def _run(input_data=None, **kwargs):
            # LangChain 1.0: StructuredTool.run(dict) no longer spreads
            # dict as **kwargs. The dict lands as the first positional
            # argument. Older LangChain 0.3 + bare-kwargs callers still
            # work via the **kwargs fallback. Normalise to a dict for
            # ScriptSandbox.
            if input_data is None:
                input_data = kwargs
            elif kwargs:
                # Merge — later kwargs win on conflict, matches 0.3
                # behaviour where LLM args were merged into input schema.
                input_data = {**input_data, **kwargs}
            input_data = _unwrap_placeholder_data(cfg.code, input_data)
            try:
                return ScriptSandbox.execute(cfg.code, input_data, cfg.timeout)
            except SkillSecurityError as e:
                return f"SecurityError: {e}"
            except SkillTimeoutError as e:
                return f"TimeoutError: {e}"
            except SkillExecutionError as e:
                return f"ExecutionError: {e}"

        tool = StructuredTool.from_function(
            func=_run,
            name=f"skill_{skill.id}_script",
            description=str(skill.description or skill.name or f"Run script for skill {skill.id}"),
            args_schema=input_model,
            # P1-4:脚本就是任意代码执行 —— 永远算有破坏面,PVE 校验器
            # 会在执行前拦一道。
            metadata={
                "side_effecting": True,
                "skill_type": "script",
                # P1-3:脚本执行不进校验器(D4 拍板只覆盖 http 写操作 +
                # text2sql)。脚本的返回值一般是确定性结果,模型自己看得懂。
                "verifier_required": False,
            },
        )
        return tool
