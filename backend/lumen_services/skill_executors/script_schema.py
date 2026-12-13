"""Script skill 的入参 schema 推导(从脚本 ``main()`` 签名反推)。

为什么需要这个:script 类技能如果 ``type_config.input_schema`` 没写,以前
只能给模型一个占位 schema(单个 ``data`` 字段)。模型很听话 —— 它会照着
schema 把所有参数塞进 ``data`` 里传回来,于是脚本收到的是
``main(data={...})``,直接 ``TypeError``。等于是"没写 schema 的脚本技能
在运行时是坏的"。

修法:用 ``ast`` 解析脚本源码,找到 ``main()`` 的形参列表,自动拼一份
JSON Schema 暴露给模型。这样模型看到的就是真实参数名
(``{"x": {"type": "integer"}}``),调用时也直接传 ``x=5``。

推导不出来的情况(没有 ``main`` / 带 ``*args`` / 语法错误)一律返回
``None``,由调用方回退到占位 schema —— 推导是"锦上添花",不能因为解析
失败就把技能弄坏。
"""
from __future__ import annotations

import ast
from typing import Any, Dict, List, Optional

#: 注解 → JSON Schema 类型。键是注解源码的子串,按顺序匹配。
_TYPE_HINTS = (
    ("bool", "boolean"),
    ("int", "integer"),
    ("float", "number"),
    ("str", "string"),
    ("list", "array"),
    ("dict", "object"),
    ("tuple", "array"),
    ("set", "array"),
)


def _json_type_for(annotation: Optional[str]) -> str:
    """把 Python 注解映射成 JSON Schema 类型。

    没有注解 → 返回空串(调用方按"不限类型"处理)。**不要**默认按 string
    处理:脚本写 ``def main(x): return x`` 时模型很可能传数字,标成 string
    会把模型带偏。
    """
    if not annotation:
        return ""
    text = annotation.strip()
    # Optional[X] / Union[...] 取第一个非 None 的分支
    if text.startswith(("Optional[", "Union[")):
        inner = text[text.find("[") + 1: -1].split(",")[0].strip()
        return _json_type_for(inner)
    lowered = text.lower()
    for needle, json_type in _TYPE_HINTS:
        if needle in lowered:
            return json_type
    return "string"


def _param_names(func: ast.FunctionDef) -> Optional[List[ast.arg]]:
    """取 ``main()`` 的形参(跳过 ``*args`` / ``**kwargs``)。

    Returns:
        形参列表;带 ``*args`` / ``**kwargs`` 时返回 ``None``
        (推导不了就别硬猜)。
    """
    args = func.args
    if args.vararg is not None or args.kwarg is not None:
        return None
    positional = list(getattr(args, "posonlyargs", [])) + list(args.args)
    if positional and positional[0].arg == "self":
        positional = positional[1:]
    return positional


def derive_input_schema(code: str) -> Optional[Dict[str, Any]]:
    """从脚本源码推导 JSON Schema(``main()`` 的形参)。

    Args:
        code: 脚本源码。

    Returns:
        JSON Schema dict;推不出来时返回 ``None``。
    """
    if not code:
        return None
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None

    main_func: Optional[ast.FunctionDef] = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "main":
            main_func = node
            break
    if main_func is None:
        return None

    params = _param_names(main_func)
    if params is None:
        return None

    # 有默认值的形参 → 非必填
    defaults = main_func.args.defaults
    required_count = len(params) - len(defaults)
    required: List[str] = []
    properties: Dict[str, Any] = {}
    default_values: Dict[str, Any] = {}
    for idx, arg in enumerate(params):
        annotation = ast.unparse(arg.annotation) if arg.annotation else None
        prop: Dict[str, Any] = {"description": arg.arg}
        json_type = _json_type_for(annotation)
        if json_type:
            prop["type"] = json_type
        properties[arg.arg] = prop
        if idx < required_count:
            required.append(arg.arg)
        else:
            # 形参默认值要一起带出去 —— LangChain 会把"没传的参数"按 schema
            # 的默认值传给脚本,不带上就等于用 None 覆盖掉脚本自己的默认值。
            default_node = defaults[idx - required_count]
            try:
                default_values[arg.arg] = ast.literal_eval(default_node)
            except (ValueError, SyntaxError):
                # 不是字面量(比如 ``None`` 以外的自定义表达式)→ 不猜
                default_values[arg.arg] = None

    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "defaults": default_values,
    }


def main_accepts_param(code: str, name: str) -> bool:
    """判断脚本的 ``main()`` 是否接受名为 ``name`` 的形参。

    用于"要不要剥掉占位 ``data`` 包装":脚本真的有个 ``data`` 形参时
    不能剥,否则把参数传错位置。
    """
    if not code:
        return False
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "main":
            params = _param_names(node)
            if params is None:
                return False
            return any(p.arg == name for p in params)
    return False


def unwrap_placeholder_data(code: str, input_data: Any) -> Any:
    """剥掉占位字段 ``data`` 包装。

    模型有时仍会把参数整体塞进 ``data``(比如 schema 推不出来、只剩占位
    字段时)。这时脚本收到的是 ``main(data={...})`` → TypeError。脚本的
    ``main()`` 真的没有 ``data`` 形参时,把壳剥掉再交给沙箱。

    脚本确实有 ``data`` 形参时**不能**剥 —— 否则参数传错位置。
    """
    if not isinstance(input_data, dict) or set(input_data.keys()) != {"data"}:
        return input_data
    inner = input_data.get("data")
    if not isinstance(inner, dict):
        return input_data
    if main_accepts_param(code, "data"):
        return input_data
    return inner


__all__ = ["derive_input_schema", "main_accepts_param", "unwrap_placeholder_data"]

