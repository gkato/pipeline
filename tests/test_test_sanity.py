"""Structural-defect detection for staged RED tests (test_sanity)."""

from __future__ import annotations

import test_sanity


def test_flags_text_colon_digit_bind_collision() -> None:
    src = '''
def test_immutable(pg_url):
    with pytest.raises(ProgrammingError):
        conn.execute(text("UPDATE v SET d = '{\\"x\\":1}'::jsonb WHERE id = :id"), {"id": vid})
'''
    defects = test_sanity.scan_text(src)
    assert defects and "bind parameter" in defects[0]


def test_ignores_colon_digit_outside_text_sql() -> None:
    # a `postgres:16-alpine` image tag has a colon-digit but is NOT a text() SQL bind collision
    src = '''
def test_schema():
    with PostgresContainer("postgres:16-alpine") as pg:
        conn.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": tid})
'''
    assert test_sanity.scan_text(src) == []


def test_clean_bound_jsonb_is_sound() -> None:
    # the fixed form binds the jsonb value, so no ':<digit>' collision
    src = '''
    conn.execute(text("UPDATE v SET d = CAST(:val AS jsonb) WHERE id = :id"),
                 {"val": '{"x": 1}', "id": vid})
'''
    assert test_sanity.scan_text(src) == []


def test_scan_file_missing_is_empty(tmp_path) -> None:
    assert test_sanity.scan_file(tmp_path / "nope.py") == []


def test_flags_hardcoded_workflow_name() -> None:
    bad = 'conn.execute(text("INSERT INTO workflow (id, tenant_id, name) VALUES (:id, :t, \'wf\')"))'
    d = test_sanity.scan_text(bad)
    assert d and "uq_workflow_tenant_name" in d[0]


def test_unique_workflow_name_is_sound() -> None:
    # name concatenated with the row id is unique -> not flagged
    good = ('conn.execute(text("INSERT INTO workflow (id, tenant_id, name) '
            'VALUES (:id, :t, \'wf-\' || CAST(:id AS text))"))')
    assert test_sanity.scan_text(good) == []


def test_workflow_status_literal_not_flagged() -> None:
    # a literal STATUS (not the unique-constrained name) must not false-positive
    ok = ('conn.execute(text("INSERT INTO workflow (id, tenant_id, name, status) '
          'VALUES (:id, :t, \'wf-\' || CAST(:id AS text), \'active\')"))')
    assert test_sanity.scan_text(ok) == []
