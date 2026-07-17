"""ITEM-0004 / T1 (RED until coder.py implements parsing + guards)."""

from __future__ import annotations

import pytest
from coder import ParseError, check_scope, parse_files
from schemas import Executor, Gate, Task

GOOD = """Sure, here you go:

# file: src/a.py
```python
VALUE = "ok"
```

and a second file:

# file: src/b.py
```python
OTHER = 1
```
"""


def _task(**kw: object) -> Task:
    base: dict[str, object] = dict(
        id="T1",
        title="t",
        depends_on=[],
        target_files=["src/a.py", "src/b.py"],
        context_files=[],
        test_file="tests/test_a.py",
        instruction="x",
        gate=Gate(test="pytest -q"),
        executor=Executor.LOCAL,
    )
    base.update(kw)
    return Task(**base)  # type: ignore[arg-type]


def test_parse_extracts_whole_files() -> None:
    files = parse_files(GOOD)
    assert set(files) == {"src/a.py", "src/b.py"}
    assert files["src/a.py"] == 'VALUE = "ok"\n'
    assert files["src/b.py"] == "OTHER = 1\n"


def test_parse_without_file_blocks_raises() -> None:
    with pytest.raises(ParseError):
        parse_files("no files here, just chatter")


def test_parse_unclosed_fence_is_truncation() -> None:
    truncated = "# file: src/a.py\n```python\nVALUE = 'unterminated"
    with pytest.raises(ParseError):
        parse_files(truncated)


def test_scope_rejects_editing_the_test_file() -> None:
    reason = check_scope({"tests/test_a.py": "x"}, _task())
    assert reason is not None


def test_scope_rejects_out_of_scope_paths() -> None:
    reason = check_scope({"src/evil.py": "x"}, _task())
    assert reason is not None


def test_scope_allows_target_files() -> None:
    assert check_scope({"src/a.py": "x", "src/b.py": "y"}, _task()) is None
