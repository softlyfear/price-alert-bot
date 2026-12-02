"""Verify the manual availability mark on a migrated file-backed database."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import create_sqlite_engine
from app.models.product import Product
from tests.integration.test_product_last_failure_migration import _REPO_ROOT
from tests.integration.test_product_last_failure_migration import _STATUS_REVISION
from tests.integration.test_product_last_failure_migration import _migrate

_REVISION = "d32e7ac914bf"
_MARKS = "SELECT id, manual_out_of_stock_at FROM products ORDER BY id"
_VERSION = "SELECT version_num FROM alembic_version"


def _apply(path: Path, action: str, revision: str) -> None:
    result = _migrate(path, action, revision)
    assert result.returncode == 0, result.stderr


@asynccontextmanager
async def _transaction(path: Path) -> AsyncIterator[AsyncConnection]:
    engine = create_sqlite_engine(path)
    try:
        async with engine.begin() as conn:
            yield conn
    finally:
        await engine.dispose()


def _layout(conn: Connection) -> dict[str, object]:
    schema = inspect(conn)
    return {
        "rootpages": conn.exec_driver_sql(
            "SELECT name, rootpage FROM sqlite_schema "
            "WHERE tbl_name IN ('users', 'products', 'alerts') ORDER BY name"
        ).all(),
        "tables": {
            table: (
                schema.get_pk_constraint(table),
                schema.get_indexes(table),
                schema.get_unique_constraints(table),
                schema.get_check_constraints(table),
                schema.get_foreign_keys(table),
            )
            for table in ("users", "products", "alerts")
        },
    }


async def _rows(conn: AsyncConnection, query: str) -> list[tuple[object, ...]]:
    return [tuple(row) for row in await conn.exec_driver_sql(query)]


async def _stored_rows(
    conn: AsyncConnection, product_columns: str
) -> dict[str, list[tuple[object, ...]]]:
    return {
        "users": await _rows(conn, "SELECT * FROM users ORDER BY id"),
        "products": await _rows(
            conn, f"SELECT {product_columns} FROM products ORDER BY id"
        ),
        "alerts": await _rows(conn, "SELECT * FROM alerts ORDER BY id"),
    }


async def _seed(path: Path) -> None:
    _apply(path, "upgrade", _STATUS_REVISION)
    async with _transaction(path) as conn:
        await conn.exec_driver_sql("INSERT INTO users (id,tg_user_id) VALUES (1,100)")
        await conn.exec_driver_sql(
            "INSERT INTO products (id,user_id,marketplace,article,product_name,"
            "current_price,previous_price,initial_price,last_checked_at,price_fetched_at,"
            "last_failure,wb_size_id,wb_size_name) VALUES "
            "(3,1,'wb',123,'Boots',1200,1300,1400,'2026-01-02 00:00:00',"
            "'2026-01-01 00:00:00','out_of_stock',42,'42'),"
            "(4,1,'ozon',456,'Coat',2200,2300,2400,'2026-01-02 00:00:00',"
            "'2026-01-01 00:00:00','blocked',0,NULL),"
            "(900,1,'wb',789,'Deleted',1,NULL,NULL,NULL,NULL,NULL,0,NULL)"
        )
        await conn.exec_driver_sql("DELETE FROM products WHERE id=900")
        await conn.exec_driver_sql(
            "INSERT INTO alerts (id,user_id,product_id,target_price,direction,"
            "is_active,triggered_at) VALUES "
            "(12,1,3,1100,'below',1,'2026-01-01 00:00:00'),"
            "(13,1,4,2700,'above',0,NULL)"
        )


@pytest.mark.asyncio
async def test_empty_upgrade_has_one_head_containing_the_manual_mark(
    tmp_path: Path,
) -> None:
    path = tmp_path / "empty.sqlite"
    config = Config()
    config.set_main_option("script_location", str(_REPO_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)
    (head,) = scripts.get_heads()
    assert _REVISION in {script.revision for script in scripts.walk_revisions()}
    revision = scripts.get_revision(_REVISION)
    assert revision is not None
    assert revision.down_revision == _STATUS_REVISION

    _apply(path, "upgrade", "head")
    async with _transaction(path) as conn:
        assert await _rows(conn, _VERSION) == [(head,)]
        assert await _rows(conn, "SELECT * FROM products") == []
        assert await _rows(
            conn,
            """SELECT "notnull", dflt_value, pk FROM pragma_table_info('products')
            WHERE name = 'manual_out_of_stock_at'""",
        ) == [(0, None, 0)]


@pytest.mark.asyncio
async def test_upgrade_roundtrip_preserves_rows_and_layout_except_manual_mark(
    tmp_path: Path,
) -> None:
    path = tmp_path / "roundtrip.sqlite"
    await _seed(path)
    async with _transaction(path) as conn:
        columns = ", ".join(
            (await conn.exec_driver_sql("SELECT * FROM products")).keys()
        )
        before = await _stored_rows(conn, columns)
        layout = await conn.run_sync(_layout)

    _apply(path, "upgrade", "head")
    async with _transaction(path) as conn:
        assert await _rows(conn, _MARKS) == [(3, None), (4, None)]
        await conn.exec_driver_sql(
            "UPDATE products SET manual_out_of_stock_at=? WHERE id=3",
            ("2026-02-01 12:20:30.123456",),
        )

    _apply(path, "upgrade", "head")
    async with _transaction(path) as conn:
        async with AsyncSession(bind=conn) as session:
            product = await session.get(Product, 3)
            assert product is not None
            assert product.manual_out_of_stock_at == datetime(
                2026, 2, 1, 12, 20, 30, 123456, tzinfo=UTC
            )
            assert product.manual_out_of_stock_at.tzinfo is UTC
        assert await _stored_rows(conn, columns) == before
        assert await conn.run_sync(_layout) == layout
        assert await _rows(conn, "PRAGMA foreign_key_check") == []

    _apply(path, "downgrade", _STATUS_REVISION)
    async with _transaction(path) as conn:
        assert (
            ", ".join((await conn.exec_driver_sql("SELECT * FROM products")).keys())
            == columns
        )
        assert await _rows(conn, _VERSION) == [(_STATUS_REVISION,)]
        assert await _stored_rows(conn, "*") == before
        assert await conn.run_sync(_layout) == layout
        assert await _rows(conn, "PRAGMA foreign_key_check") == []

    _apply(path, "upgrade", "head")
    async with _transaction(path) as conn:
        assert await _stored_rows(conn, columns) == before
        assert await conn.run_sync(_layout) == layout
        assert await _rows(conn, _MARKS) == [(3, None), (4, None)]
        assert await _rows(conn, "PRAGMA foreign_key_check") == []
        new_id = (
            await conn.exec_driver_sql(
                "INSERT INTO products (user_id,marketplace,article,product_name,"
                "current_price) VALUES (1,'wb',789,'New',1500) RETURNING id"
            )
        ).scalar_one()
        assert new_id == 901

        with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
            await conn.exec_driver_sql(
                "INSERT INTO products (user_id,marketplace,article,product_name,"
                "current_price,wb_size_id) VALUES (1,'wb',123,'Duplicate',1200,42)"
            )
        await conn.exec_driver_sql("DELETE FROM products WHERE id=3")
        assert await _rows(conn, "SELECT id FROM alerts ORDER BY id") == [(13,)]
