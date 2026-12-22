# ORM 模型规范:annotated declarative 风格

> 背景:SQLAlchemy 的 mypy 插件(`sqlalchemy.ext.mypy.plugin`,**官方已标 DEPRECATED**)
> 有两个致命问题:
>
> 1. 对 legacy `Column()` 风格一律推断成 `T | None`,哪怕列是 `nullable=False`
>    —— API 层涌出 366 条假的 `arg-type` 错误。
> 2. 它只认 1.x 的 `Column()` 构造,**认不了 2.0 的 `mapped_column()`**:
>    插件合成的 `__init__` 签名会漏掉所有映射列,于是 `User(name="x")`
>    这种完全正确的调用报 "Unexpected keyword argument"(一度 378 条)。
>
> SQLAlchemy 2.0 自带 `Mapped[T]` 原生类型(属性访问走 ORMDescriptor 描述符
> 协议),`DeclarativeBase` 又是**静态可分析**的类 —— 所以插件根本不需要,
> `backend/mypy.ini` 里已经把它摘掉了(只留 `pydantic.mypy`)。
>
> annotated 声明式风格(`Mapped[...] = mapped_column(...)`)能精确表达可空性,
> 并且 `mapped_column()` 接受的参数和 `Column()` 完全一样 —— **DDL 逐字节不变**。

## 转换规则

```python
# 之前
name = Column(String(100), nullable=False, index=True)

# 之后
name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
```

### 1. DDL 必须逐字节不变(硬性)

只允许改两件事:左边的类型标注、`Column(` → `mapped_column(`。
`mapped_column()` 的**参数必须一字不差**地照抄 `Column()` 的参数。

禁止增删:`nullable=` / `index=` / `unique=` / `default=` / `server_default=` /
`onupdate=` / `ForeignKey(...)` / `Computed(...)` / `primary_key=` /
`autoincrement=` / 显式列名 —— 以及 `__tablename__` / `__table_args__` /
`Index(...)` / `UniqueConstraint(...)` / 方法 / property / 中文注释。

### 2. 可空性规则

| 列的声明 | 标注 |
|---|---|
| `nullable=False` | `Mapped[T]` |
| `primary_key=True` | `Mapped[T]`(SQLAlchemy 强制 PK 为 NOT NULL) |
| `nullable=True` 或没写 `nullable=` | `Mapped[T | None]` |

**不要**因为「有 `default=` 就认为非空」—— 按声明的 `nullable` 来。

### 3. Python 类型对照

| SQLAlchemy 类型 | Python 类型 |
|---|---|
| `Integer` / `BigInteger` / `SmallInteger` | `int` |
| `String` / `Text` / `Unicode` / `Enum` | `str` |
| `Boolean` | `bool` |
| `DateTime` | `datetime` |
| `Date` | `date` |
| `Time` | `time` |
| `Float` | `float` |
| `Numeric` / `Decimal` | `Decimal` |
| `JSON` | `dict` |
| `LargeBinary` | `bytes` |
| `PickleType` | `Any` |

需要时补 import(`from datetime import datetime` 等)。

### 4. relationship 必须加类型标注

不加标注 mypy 会报 `Can't infer type of "xxx"`。

```python
# scalar(多对一 / 一对一)
tenant: Mapped["Tenant"] = relationship("Tenant", backref="users")

# collection(一对多 / 多对多)
members: Mapped[List["AgentTeamMember"]] = relationship(
    "AgentTeamMember", back_populates="team", cascade="all, delete-orphan"
)
```

**怎么判断 scalar 还是 collection**:看外键在哪张表上。

- 外键在**对方**表 → 本表这边是 collection(一对方多)
- 外键在**本表** → 本表这边是 scalar(多对一)
- `secondary=` → 一律 collection
- `backref="xxx"` 且对方持有 FK → collection
- `foreign_keys=[...]` 指向本表的列 → scalar

前向引用用字符串 + `TYPE_CHECKING` 导入块:

```python
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查器解析前向引用
    from lumen_models.tenant import Tenant
```

### 5. import 调整

- 加 `from sqlalchemy.orm import Mapped, mapped_column`(以及 `relationship`)
- `Column` 不再被引用时从 `from sqlalchemy import ...` 里删掉(ruff F401 会报)
  —— 但 `__table_args__` 里还用到 `Column` 就保留(纯 `Index(...)` / `UniqueConstraint(...)`
  的写法不需要 `Column`;只有自己拼 `Column(...)` 放进 `__table_args__` 才要留)
- `List` 从 `typing` 导入

## 自检

```bash
cd backend
# 1) mypy:全量 0 错误才算过(基线已经是 0,门禁是硬拦)
python -m mypy --config-file mypy.ini lumen_api/ lumen_models/

# 2) 运行时:模型要能 import 并配置 mapper
python -c "import lumen_models.<mod>; from sqlalchemy.orm import configure_mappers; configure_mappers(); print('OK')"
```

> 类型错误**不属于**模型文件的「可以先放着」范畴 —— 门禁基线已经是 0,
> 任何一条 `arg-type` 都会让 CI 挂掉。模型改完必须连带把调用点一起修。

## DDL 对比(收尾时统一做)

`backend/scripts/dump_orm_ddl.py` 会从 ORM 元数据渲染全部表的 CREATE TABLE /
CREATE INDEX。迁移前后各跑一次,`diff` 必须为空:

```bash
cd backend
python scripts/dump_orm_ddl.py /tmp/ddl_before.sql
# ... 迁移 ...
python scripts/dump_orm_ddl.py /tmp/ddl_after.sql
diff /tmp/ddl_before.sql /tmp/ddl_after.sql   # 必须无输出
```
