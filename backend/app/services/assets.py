"""资产管理数据访问：主机 / 资产组 / 主机成员 / 实例挂载。

口径（PRD4 V4.0 / PRD1.3）：
- 数据库类型（db_type）与架构（form）都挂在资产组上，组内成员/实例与组类型一致；
- 成员角色由「数据库类型 + 架构」共同决定（PRD1.3 2.1），跨类型角色不再互现；
- 资产组成员是主机，CPU / 内存 / license 全部登记在主机层；
- 组汇总 = 组内各主机登记值之和；
- 主机全平台唯一，可被多个资产组（含跨类型）共用（各组分别计入）；
- 实例挂到"组内主机成员"下，一个实例最多挂载一次。
"""

from __future__ import annotations

from typing import Any

import asyncpg

# 类型 -> 可选架构（SQL Server 没有主从，Always On 复用 cluster 形态）
TYPE_FORMS: dict[str, set[str]] = {
    "oracle": {"cluster", "master_slave", "standalone"},
    "mysql": {"cluster", "master_slave", "standalone"},
    "postgresql": {"cluster", "master_slave", "standalone"},
    "sqlserver": {"cluster", "standalone"},
}

# 类型 -> 形态 -> 允许的成员角色（PRD1.4 2.1：按类型+架构严格区分）
# - Oracle 集群 = RAC 节点 + DG 备库；MySQL/PG 集群 = MGR 节点 + 从库；SQL Server 集群为主副本/副本
TYPE_FORM_ROLES: dict[str, dict[str, set[str]]] = {
    "oracle": {
        "cluster": {"rac_node", "standby"},
        "master_slave": {"primary", "standby"},
        "standalone": {"standalone"},
    },
    "mysql": {
        "cluster": {"mgr_node", "standby"},
        "master_slave": {"primary", "standby"},
        "standalone": {"standalone"},
    },
    "postgresql": {
        "cluster": {"mgr_node", "standby"},
        "master_slave": {"primary", "standby"},
        "standalone": {"standalone"},
    },
    "sqlserver": {
        "cluster": {"primary", "standby"},
        "standalone": {"standalone"},
    },
}

PRODUCTION = "production"


def allowed_roles(db_type: str, form: str) -> set[str]:
    """类型 + 架构下允许的成员角色集合（非法组合返回空集）。"""
    return TYPE_FORM_ROLES.get(db_type, {}).get(form, set())



def _deprecated(environment: str) -> bool:
    return environment not in ("production", "test")


async def list_hosts(pool: asyncpg.Pool) -> list[dict[str, Any]]:
    rows = await pool.fetch("SELECT * FROM hosts ORDER BY name, id")
    return [dict(row) for row in rows]


async def get_host(pool: asyncpg.Pool, host_id: int) -> dict[str, Any] | None:
    row = await pool.fetchrow("SELECT * FROM hosts WHERE id = $1", host_id)
    return dict(row) if row else None


async def list_groups(pool: asyncpg.Pool) -> list[dict[str, Any]]:
    """按「数据库类型 → 形态 → 分区内 sort_order」稳定排序返回资产组。"""
    groups = await pool.fetch(
        "SELECT * FROM asset_groups ORDER BY db_type, form, sort_order, id"
    )
    member_rows = await pool.fetch(
        """
        SELECT m.id AS member_id, m.group_id, m.role, h.id AS host_id, h.name AS host_name,
               h.ip AS host_ip, h.cpu_cores, h.memory_gb, h.license_count
        FROM asset_group_members m
        JOIN hosts h ON h.id = m.host_id
        ORDER BY m.group_id, m.id
        """
    )
    instance_rows = await pool.fetch(
        """
        SELECT i.id, i.name, i.db_type, i.environment, i.business_system, i.asset_member_id
        FROM instances i
        WHERE i.asset_member_id IS NOT NULL
        ORDER BY i.id
        """
    )
    # v2.1：自定义录入实例（纯文本，仅随资产组展示）
    custom_rows = await pool.fetch(
        """
        SELECT id, group_id, name, db_type, host, port, database_name, created_at, updated_at
        FROM asset_custom_instances
        ORDER BY group_id, id
        """
    )
    custom_by_group: dict[int, list[dict[str, Any]]] = {}
    for row in custom_rows:
        item = dict(row)
        item["id"] = int(item["id"])
        item["group_id"] = int(item["group_id"])
        custom_by_group.setdefault(item["group_id"], []).append(item)

    instances_by_member: dict[int, list[dict[str, Any]]] = {}
    for row in instance_rows:
        instances_by_member.setdefault(int(row["asset_member_id"]), []).append(
            {
                "instance_id": int(row["id"]),
                "instance_name": row["name"],
                "db_type": row["db_type"],
                "environment": row["environment"],
                "environment_deprecated": _deprecated(row["environment"]),
                "business_system": row["business_system"],
            }
        )

    members_by_group: dict[int, list[dict[str, Any]]] = {}
    for row in member_rows:
        member_id = int(row["member_id"])
        members_by_group.setdefault(int(row["group_id"]), []).append(
            {
                "member_id": member_id,
                "host_id": int(row["host_id"]),
                "host_name": row["host_name"],
                "host_ip": row["host_ip"],
                "cpu_cores": int(row["cpu_cores"] or 0),
                "memory_gb": int(row["memory_gb"] or 0),
                "license_count": int(row["license_count"] or 0),
                "role": row["role"],
                "instances": instances_by_member.get(member_id, []),
            }
        )

    result: list[dict[str, Any]] = []
    for group in groups:
        gid = int(group["id"])
        item = dict(group)
        members = members_by_group.get(gid, [])
        item["members"] = members
        item["member_count"] = len(members)
        item["cpu_cores_total"] = sum(member["cpu_cores"] for member in members)
        item["memory_gb_total"] = sum(member["memory_gb"] for member in members)
        item["license_total"] = sum(member["license_count"] for member in members)
        item["custom_instances"] = custom_by_group.get(gid, [])
        result.append(item)
    return result


async def get_group(pool: asyncpg.Pool, group_id: int) -> dict[str, Any] | None:
    for item in await list_groups(pool):
        if item["id"] == group_id:
            return item
    return None


async def group_meta(pool: asyncpg.Pool, group_id: int) -> Any | None:
    """组的类型与形态（db_type + form）。"""
    return await pool.fetchrow(
        "SELECT db_type, form FROM asset_groups WHERE id = $1", group_id
    )


def combo_valid(db_type: str, form: str) -> bool:
    """类型 + 架构是否为合法组合（PRD4 2.2）。"""
    return form in TYPE_FORMS.get(db_type, set())


async def count_mounted_instances(pool: asyncpg.Pool, group_id: int) -> int:
    """组内已挂载的实例数（用于判断组是否锁定了类型）。"""
    return int(
        await pool.fetchval(
            "SELECT count(*) FROM instances i "
            "JOIN asset_group_members m ON i.asset_member_id = m.id "
            "WHERE m.group_id = $1",
            group_id,
        )
        or 0
    )


async def member_row(pool: asyncpg.Pool, group_id: int, host_id: int) -> Any | None:
    return await pool.fetchrow(
        "SELECT id, role FROM asset_group_members WHERE group_id = $1 AND host_id = $2",
        group_id,
        host_id,
    )


async def instance_row(pool: asyncpg.Pool, instance_id: int) -> Any | None:
    return await pool.fetchrow(
        "SELECT id, name, db_type, environment, asset_member_id FROM instances WHERE id = $1",
        instance_id,
    )


async def count_members(pool: asyncpg.Pool, group_id: int) -> int:
    return int(
        await pool.fetchval(
            "SELECT count(*) FROM asset_group_members WHERE group_id = $1", group_id
        )
        or 0
    )


async def next_sort_order(pool: asyncpg.Pool, db_type: str, form: str) -> int:
    """同一「类型 + 形态」分区内新资产组的默认序号（追加到末尾）。"""
    value = await pool.fetchval(
        "SELECT COALESCE(MAX(sort_order) + 1, 0) FROM asset_groups "
        "WHERE db_type = $1 AND form = $2",
        db_type,
        form,
    )
    return int(value or 0)


async def list_unmanaged_instances(pool: asyncpg.Pool) -> list[dict[str, Any]]:
    """生产环境且尚未挂载到任何资产组的实例。"""
    rows = await pool.fetch(
        """
        SELECT id, name, db_type, environment
        FROM instances
        WHERE environment = $1 AND asset_member_id IS NULL
        ORDER BY id
        """,
        PRODUCTION,
    )
    return [
        {
            "id": int(row["id"]),
            "name": row["name"],
            "db_type": row["db_type"],
            "environment": row["environment"],
        }
        for row in rows
    ]
