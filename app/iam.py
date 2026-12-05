"""S2-IAM 的接口桩。

真实实现由 S2-IAM 工单提供（JWT 验签 + 用户/角色/数据范围查询）。本单只依赖
`PrincipalProvider.resolve()` 这一个方法，上线时把 `HeaderPrincipalProvider`
换成 `IamPrincipalProvider` 即可，业务代码一行不改。

角色口径：
- member   普通成员，不能导出审计记录、不能审批
- auditor  审计员，可申请、可审批本 org 的申请（不能批自己的）
- admin    系统管理员，可申请、可审批本 org 的申请（不能批自己的）
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import unquote

from app.errors import ApiError, forbidden

ROLE_MEMBER = "member"
ROLE_AUDITOR = "auditor"
ROLE_ADMIN = "admin"
ALL_ROLES = (ROLE_MEMBER, ROLE_AUDITOR, ROLE_ADMIN)


@dataclass(frozen=True, slots=True)
class Principal:
    """一个已认证的调用者。site_ids 为 None 表示该主体不受站点限制。"""

    id: uuid.UUID
    name: str
    role: str
    org_ids: frozenset[uuid.UUID]
    primary_org_id: uuid.UUID
    site_ids: frozenset[uuid.UUID] | None = None

    @property
    def is_auditor(self) -> bool:
        return self.role in (ROLE_AUDITOR, ROLE_ADMIN)

    def can_request(self) -> bool:
        return self.is_auditor

    def can_approve(self) -> bool:
        return self.is_auditor

    def in_org_scope(self, org_id: uuid.UUID) -> bool:
        return org_id in self.org_ids

    def site_allowed(self, site_id: uuid.UUID | None) -> bool:
        if self.site_ids is None:
            return True
        if site_id is None:
            # 站点受限主体看不到"全站"范围的申请，避免借无 site 的记录越界
            return False
        return site_id in self.site_ids

    def assert_org(self, org_id: uuid.UUID) -> None:
        if not self.in_org_scope(org_id):
            raise forbidden(
                "scope_denied",
                "该数据范围不在你的权限内",
                org_id=str(org_id),
            )

    def assert_site(self, site_id: uuid.UUID | None) -> None:
        if not self.site_allowed(site_id):
            raise forbidden("scope_denied", "该站点不在你的数据范围内", site_id=str(site_id))

    def require_auditor(self) -> None:
        if not self.is_auditor:
            raise forbidden("role_denied", "只有审计员或系统管理员可以执行该操作")


class PrincipalProvider(Protocol):
    def resolve(self, request) -> Principal: ...


class HeaderPrincipalProvider:
    """开发/联调用的主体解析：从请求头读取。

    生产由网关在鉴权后注入同样的头，或直接换 S2-IAM 实现；
    请求头里的 role 只能代表"网关已校验过的声明"，浏览器不可直达本服务。
    """

    HEADER_ID = "x-actor-id"
    HEADER_NAME = "x-actor-name"
    HEADER_ROLE = "x-actor-role"
    HEADER_ORG = "x-actor-org"
    HEADER_SITES = "x-actor-sites"

    def resolve(self, request) -> Principal:
        headers = request.headers

        def need(key: str) -> str:
            value = headers.get(key, "").strip()
            if not value:
                raise ApiError(401, "unauthenticated", f"缺少认证信息：{key}")
            return value

        try:
            actor_id = uuid.UUID(need(self.HEADER_ID))
            org_id = uuid.UUID(need(self.HEADER_ORG))
        except ValueError as exc:
            raise ApiError(401, "unauthenticated", "认证信息格式错误") from exc
        role = headers.get(self.HEADER_ROLE, ROLE_MEMBER).strip() or ROLE_MEMBER
        if role not in ALL_ROLES:
            raise ApiError(401, "unauthenticated", f"未知角色 {role}")
        sites_raw = headers.get(self.HEADER_SITES, "").strip()
        site_ids: frozenset[uuid.UUID] | None
        if sites_raw:
            try:
                site_ids = frozenset(uuid.UUID(p.strip()) for p in sites_raw.split(",") if p.strip())
            except ValueError as exc:
                raise ApiError(401, "unauthenticated", "站点范围格式错误") from exc
        else:
            site_ids = None
        name = headers.get(self.HEADER_NAME, "").strip()
        if name:
            # HTTP 头只能是 ASCII，网关会把中文姓名做百分号编码后放进来，这里还原
            name = unquote(name)
        else:
            name = f"user-{str(actor_id)[:8]}"
        return Principal(
            id=actor_id,
            name=name,
            role=role,
            org_ids=frozenset({org_id}),
            primary_org_id=org_id,
            site_ids=site_ids,
        )
