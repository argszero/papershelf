"""依赖上限：让**不锁版本**的安装也不会把应用打崩。

`fastapi` 0.165.1 的 telemetry 用**三个位置参数**调
`opentelemetry._logs.get_logger(name, version, provider, schema_url=…)`；而
`opentelemetry-api` 1.46.0 把 `name` 之后的参数全改成 keyword-only ⇒ 每次建 app 都抛
`TypeError`，凡是用 client fixture 的用例在 setup 就 error（main CI run 47393568697：
125 failed、86 errors）；1.46.1 已经改回位置参数。

所以 `pyproject.toml` 只排除**那一版**（`>=1.44.0` 是 fastapi 自己声明的下限，不是我加的
约束）。这里读**声明式 specifier**，不用子串匹配 —— 子串在"旁边另写了一条上限"时照样是
绿的，量不出东西来。
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.requirements import Requirement

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def _requirement(name: str) -> Requirement:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    for raw in data["project"]["dependencies"]:
        req = Requirement(raw)
        if req.name == name:
            return req
    raise AssertionError(f"[project] dependencies 里没有 {name}")


def test_the_broken_opentelemetry_release_is_refused() -> None:
    spec = _requirement("opentelemetry-api").specifier
    assert not spec.contains("1.46.0"), (
        "opentelemetry-api 1.46.0 把 get_logger 的参数改成 keyword-only，"
        "会把 fastapi 0.165.1 的 telemetry 调用打崩"
    )


def test_the_known_good_and_fixed_releases_stay_admissible() -> None:
    spec = _requirement("opentelemetry-api").specifier
    assert spec.contains("1.45.3"), "1.45.3 是离线回归全绿的那一版"
    assert spec.contains("1.46.1"), "1.46.1 已把 get_logger 的位置参数改回来"


def test_the_floor_is_not_pushed_above_what_fastapi_declares() -> None:
    """fastapi 声明 `opentelemetry-api>=1.44.0`；这里不许把下限抬到它之上。"""
    spec = _requirement("opentelemetry-api").specifier
    assert spec.contains("1.44.0")
    assert spec.contains("1.45.0")
