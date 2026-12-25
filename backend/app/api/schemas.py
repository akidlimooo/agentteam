"""API 请求 / 响应模型。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

DBType = Literal["oracle", "mysql", "postgresql", "sqlserver"]

# V3 环境枚举收敛：只保留生产/测试
Environment = Literal["production", "test"]


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    username: str


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(min_length=1)
    new_password: str = Field(min_length=6, max_length=128)


class InstanceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    db_type: DBType
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)
    # v1.2：数据库名与密码改为必填（前端实时校验 + 后端强制）
    database_name: str = Field(min_length=1, max_length=128)
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)
    business_system: str | None = Field(default=None, max_length=128)
    remark: str | None = Field(default=None, max_length=512)
    environment: Environment = "production"
    enabled: bool = True
    # v2.5：实例级采样间隔，为空时沿用全局配置
    sample_interval_s: int | None = Field(default=None, ge=5, le=300)

    @field_validator("name", "host", "username", "database_name")
    @classmethod
    def strip_required(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("不能为空")
        return stripped


class InstanceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    db_type: DBType | None = None
    host: str | None = Field(default=None, min_length=1, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    # 更新时传空串会被拒绝；传 None/不传表示保持原值
    database_name: str | None = Field(default=None, min_length=1, max_length=128)
    username: str | None = Field(default=None, min_length=1, max_length=128)
    # 不传或传空表示不修改密码
    password: str | None = Field(default=None, max_length=256)
    business_system: str | None = Field(default=None, max_length=128)
    remark: str | None = Field(default=None, max_length=512)
    environment: Environment | None = None
    enabled: bool | None = None
    sample_interval_s: int | None = Field(default=None, ge=5, le=300)


class ConnectionTestRequest(BaseModel):
    db_type: DBType
    host: str
    port: int = Field(ge=1, le=65535)
    database_name: str | None = None
    username: str
    password: str = ""


class ConnectionTestResponse(BaseModel):
    ok: bool
    message: str
    version: str | None = None
    error_kind: str | None = None


class InstanceOut(BaseModel):
    id: int
    name: str
    db_type: str
    host: str
    port: int
    database_name: str | None = None
    username: str
    # v1.2：业务系统 / 备注（可空，存量数据为 None）
    business_system: str | None = None
    remark: str | None = None
    environment: str
    # 存量环境值（非 production/test）标记：仅提示管理员手工调整，不自动改库
    environment_deprecated: bool = False
    enabled: bool
    # v2.5：实例级采样间隔（为空表示沿用全局）
    sample_interval_s: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 采集状态（列表接口附带）
    last_collect_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error: str | None = None
    consecutive_failures: int = 0
    current_interval_s: int = 5
    abnormal: bool = False
    sessions_active: float = 0.0
    blocking_sessions: float = 0.0
    # v2.4：最近一次采集分阶段耗时与跳 tick 观测
    last_queue_ms: int | None = None
    last_connect_ms: int | None = None
    last_collect_ms: int | None = None
    last_stage_timings: dict[str, float] | None = None
    skipped_ticks: int = 0


class EnableRequest(BaseModel):
    enabled: bool


class SettingsUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    sample_interval_s: int | None = Field(default=None, ge=5, le=300)
    detail_retention_days: int | None = Field(default=None, ge=1, le=7)
    summary_retention_days: int | None = Field(default=None, ge=1, le=7)
    log_retention_days: int | None = Field(default=None, ge=1, le=30)
    aggregate_bucket_minutes: int | None = Field(default=None, ge=5, le=60)
    ai_provider: Literal["none", "cloud", "local"] | None = None
    ai_base_url: str | None = None
    ai_api_key: str | None = None
    ai_model: str | None = None
    ai_local_url: str | None = None
    ai_local_model: str | None = None
    ai_mask_sql: bool | None = None
    ai_max_sql_chars: int | None = Field(default=None, ge=100, le=20000)
    ai_max_input_chars: int | None = Field(default=None, ge=1000, le=400000)
    # 1.3：AI 诊断关联日志全局开关（默认关闭）
    ai_include_logs: bool | None = None
    backup_auto_enabled: bool | None = None
    backup_keep: int | None = Field(default=None, ge=1, le=60)
    backup_include_detail: bool | None = None


class DashboardKpi(BaseModel):
    instances_total: int
    instances_normal: int
    sessions_active: int
    blocking_total: int
    abnormal_instances: int


class TimeRange(BaseModel):
    start: datetime
    end: datetime


class SessionRow(BaseModel):
    session_id: str
    db_user: str | None = None
    client_addr: str | None = None
    status: str | None = None
    wait_event: str | None = None
    wait_class: str | None = None
    wait_ms: int = 0
    blocking_session_id: str | None = None
    run_time_s: float | None = None
    sql_text: str | None = None


class WaitRow(BaseModel):
    event_name: str
    wait_class: str
    total_ms: int
    samples: int
    sessions: int | None = None


class AiReportRequest(BaseModel):
    instance_id: int
    start: datetime
    end: datetime
    # 1.3：本次诊断是否关联日志（需全局开关打开才生效）
    include_logs: bool = False


class AiReportOut(BaseModel):
    id: int
    instance_id: int | None
    instance_name: str | None
    display_name: str | None = None
    start_ts: datetime
    end_ts: datetime
    status: str
    provider: str | None
    model: str | None
    progress: int
    kind: str = "diagnosis"
    log_collect_id: int | None = None
    log_meta: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: datetime | None = None
    finished_at: datetime | None = None


class UserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=6, max_length=128)
    role: Literal["admin", "viewer"] = "viewer"


class UserUpdate(BaseModel):
    enabled: bool | None = None
    password: str | None = Field(default=None, min_length=6, max_length=128)


class UserOut(BaseModel):
    id: int
    username: str
    role: str
    enabled: bool
    created_at: datetime | None = None


class LogCollectOut(BaseModel):
    id: int
    instance_id: int
    instance_name: str | None = None
    db_type: str | None = None
    status: str
    lines: int
    error_kind: str | None = None
    error_message: str | None = None
    created_at: datetime | None = None


class LogDetailOut(LogCollectOut):
    content: str = ""


class LogCollectDeleteOut(BaseModel):
    """1.4：删除采集记录的结果（含联动删除的结构化日志行数）。"""

    id: int
    deleted_entries: int = 0
    had_entries: bool = False


class LogCollectSettingsIn(BaseModel):
    """实例级日志采集配置：开关、采集间隔与采集行数（500/1000/5000）。"""

    enabled: bool | None = None
    interval_seconds: int | None = Field(default=None, ge=60, le=86400)
    # 1.4：行数只允许 500/1000/5000 三档，其它值直接 422
    filter_lines: Literal[500, 1000, 5000] | None = None


class LogCollectRunOut(BaseModel):
    status: str
    lines: int = 0
    error_kind: str | None = None
    error_message: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class LogCollectSettingsOut(BaseModel):
    instance_id: int
    enabled: bool
    interval_seconds: int
    last_collected_at: datetime | None = None
    last_run: LogCollectRunOut | None = None
    # 1.4：采集行数（500/1000/5000，默认 500）
    filter_lines: int = 500


# ===== V3 资产管理（V4.0：类型 + 架构都挂在资产组上） =====

DBType = Literal["oracle", "mysql", "postgresql", "sqlserver"]
AssetForm = Literal["cluster", "master_slave", "standalone"]
AssetRole = Literal["rac_node", "mgr_node", "primary", "standby", "standalone"]


class HostCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    ip: str = Field(min_length=1, max_length=64)
    cpu_cores: int = Field(default=0, ge=0, le=4096)
    memory_gb: int = Field(default=0, ge=0, le=1048576)
    license_count: int = Field(default=0, ge=0, le=100000)
    remark: str = Field(default="", max_length=255)

    @field_validator("name", "ip")
    @classmethod
    def strip_required(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("不能为空")
        return stripped


class HostUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    ip: str | None = Field(default=None, min_length=1, max_length=64)
    cpu_cores: int | None = Field(default=None, ge=0, le=4096)
    memory_gb: int | None = Field(default=None, ge=0, le=1048576)
    license_count: int | None = Field(default=None, ge=0, le=100000)
    remark: str | None = Field(default=None, max_length=255)

    @field_validator("name", "ip")
    @classmethod
    def strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("不能为空")
        return stripped


class HostOut(BaseModel):
    id: int
    name: str
    ip: str
    cpu_cores: int
    memory_gb: int
    license_count: int = 0
    remark: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None


class AssetGroupCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    db_type: DBType = "oracle"
    form: AssetForm
    remark: str = Field(default="", max_length=255)

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("不能为空")
        return stripped


class AssetGroupUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    db_type: DBType | None = None
    form: AssetForm | None = None
    remark: str | None = Field(default=None, max_length=255)


class AssetMemberAdd(BaseModel):
    """成员=主机：直接选主机并指定角色。"""

    host_id: int
    role: AssetRole


class AssetMemberUpdate(BaseModel):
    role: AssetRole


class MountInstanceRequest(BaseModel):
    instance_id: int


class AssetMemberInstanceOut(BaseModel):
    instance_id: int
    instance_name: str
    db_type: str
    environment: str
    environment_deprecated: bool = False
    # v1.3：实例关联的业务系统，存量数据为 NULL
    business_system: str | None = None


class AssetMemberOut(BaseModel):
    member_id: int
    host_id: int
    host_name: str
    host_ip: str
    cpu_cores: int = 0
    memory_gb: int = 0
    license_count: int = 0
    role: str
    instances: list[AssetMemberInstanceOut] = Field(default_factory=list)


class UnmanagedInstanceOut(BaseModel):
    id: int
    name: str
    db_type: str
    environment: str


class AssetCustomInstanceOut(BaseModel):
    id: int
    group_id: int
    name: str
    db_type: str
    host: str
    port: int
    database_name: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class AssetGroupOut(BaseModel):
    id: int
    name: str
    db_type: str = "oracle"
    form: str
    remark: str = ""
    sort_order: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None
    member_count: int = 0
    cpu_cores_total: int = 0
    memory_gb_total: int = 0
    license_total: int = 0
    members: list[AssetMemberOut] = Field(default_factory=list)
    # v2.1：自定义录入实例（纯文本记录，与实例管理隔离）
    custom_instances: list[AssetCustomInstanceOut] = Field(default_factory=list)


class AssetCustomInstanceCreate(BaseModel):
    """资产组自定义录入实例：仅文本记录，不进入实例管理、不采集。"""

    name: str = Field(min_length=1, max_length=128)
    # 缺省继承资产组类型；显式传入时必须与资产组一致
    db_type: DBType | None = None
    host: str = Field(min_length=1, max_length=128)
    port: int = Field(ge=1, le=65535)
    database_name: str | None = Field(default=None, max_length=128)

    @field_validator("name", "host")
    @classmethod
    def strip_custom_required(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("不能为空")
        return stripped

    @field_validator("database_name")
    @classmethod
    def strip_custom_database(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class AssetCustomInstanceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    host: str | None = Field(default=None, min_length=1, max_length=128)
    port: int | None = Field(default=None, ge=1, le=65535)
    database_name: str | None = Field(default=None, max_length=128)

    @field_validator("name", "host")
    @classmethod
    def strip_custom_update_required(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("不能为空")
        return stripped

    @field_validator("database_name")
    @classmethod
    def strip_custom_update_database(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class AssetGroupOrderUpdate(BaseModel):
    """资产组拖拽排序：同一 database type + form 分区内的完整 id 顺序。"""

    db_type: DBType
    form: AssetForm
    group_ids: list[int] = Field(min_length=1)

    @field_validator("group_ids")
    @classmethod
    def no_duplicate_ids(cls, value: list[int]) -> list[int]:
        if len(set(value)) != len(value):
            raise ValueError("资产组 id 不能重复")
        return value
