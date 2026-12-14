"""Login sessions and user–role–resource authorization."""

import hashlib
import os
import secrets
from dataclasses import dataclass
from typing import Annotated
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints
from pydantic.networks import validate_email
from pymysql import IntegrityError

from .database import Database


router = APIRouter(prefix="/api")
PASSWORDS = PasswordHasher(time_cost=2, memory_cost=32768, parallelism=1)
DUMMY_HASH = PASSWORDS.hash(secrets.token_urlsafe(24))
AUTH_COOKIE = "interview_auth"
RESOURCES = {
    "chat:use": "使用问答",
    "library:read": "查看资料库",
    "folder:create": "创建文件夹",
    "folder:edit": "重命名和移动文件夹",
    "folder:delete": "删除文件夹",
    "document:upload": "上传和重试资料",
    "document:edit": "创建和编辑 Markdown 草稿",
    "document:delete": "删除资料",
    "document:publish": "发布资料及设置公开范围",
    "rbac:manage": "管理用户与角色授权",
}
BUILTIN_ROLES = (
    ("admin", "管理员", tuple(RESOURCES)),
    ("interviewer", "面试官", ("chat:use",)),
)

Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                           pattern=r"^[a-zA-Z0-9_.-]+$")]
PasswordInput = Annotated[str, StringConstraints(min_length=1, max_length=128)]
NewPassword = Annotated[str, StringConstraints(min_length=12, max_length=128)]
RoleCode = Annotated[str, StringConstraints(min_length=1, max_length=48, pattern=r"^[a-z][a-z0-9_-]*$")]


class LoginInput(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=254)]
    password: PasswordInput


class RegistrationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    username: Username
    password: NewPassword


class PasswordChange(BaseModel):
    current_password: PasswordInput
    new_password: NewPassword


class NewUser(BaseModel):
    username: Username
    password: NewPassword
    roles: list[RoleCode] = Field(default_factory=lambda: ["interviewer"], max_length=30)


class UserStatus(BaseModel):
    active: bool


class RoleAssignments(BaseModel):
    roles: list[RoleCode] = Field(max_length=30)


class NewRole(BaseModel):
    code: RoleCode
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class ResourceAssignments(BaseModel):
    resources: list[str] = Field(max_length=len(RESOURCES))


@dataclass(frozen=True)
class Principal:
    user_id: str
    username: str
    roles: list[str]
    resources: list[str]
    must_change_password: bool = False

    def public(self):
        return {"username": self.username, "roles": self.roles,
                "resources": self.resources, "must_change_password": self.must_change_password}


def database(request: Request) -> Database:
    store = request.app.state.database
    if store is None:
        raise HTTPException(503, "请完成 MySQL 架构迁移后再使用此功能。")
    return store


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return PASSWORDS.verify(password_hash, password)
    except (InvalidHashError, VerificationError):
        return False


def set_cookie(request: Request, response: Response, name: str, value: str, max_age: int):
    secure_setting = os.getenv("APP_COOKIE_SECURE", "").strip().lower()
    secure = request.url.scheme == "https" if not secure_setting else secure_setting in ("true", "1")
    response.set_cookie(name, value, max_age=max_age, httponly=True, secure=secure, samesite="lax")


def get_principal(request: Request) -> Principal:
    token = request.cookies.get(AUTH_COOKIE)
    if not token:
        raise HTTPException(401, "请先登录。")
    with database(request).transaction() as cur:
        cur.execute("""
            SELECT u.id, u.username, u.must_change_password FROM auth_session a
            JOIN `user` u ON u.id = a.user_id
            WHERE a.token_hash = %s AND a.expires_at > UTC_TIMESTAMP(6)
            AND a.revoked_at IS NULL AND u.active = TRUE
        """, (digest(token),))
        user = cur.fetchone()
        if not user:
            raise HTTPException(401, "登录已失效，请重新登录。")
        cur.execute("""
            SELECT r.code, rr.resource_code FROM user_role ur JOIN `role` r ON r.id = ur.role_id
            LEFT JOIN role_resource rr ON rr.role_id = r.id WHERE ur.user_id = %s AND r.code <> 'visitor'
        """, (user["id"],))
        rows = cur.fetchall()
    must_change = bool(user["must_change_password"])
    return Principal(
        user["id"], user["username"], sorted({row["code"] for row in rows}),
        [] if must_change else sorted({row["resource_code"] for row in rows if row["resource_code"]}),
        must_change,
    )


def require(resource: str):
    def check(principal: Principal = Depends(get_principal)) -> Principal:
        if resource not in principal.resources:
            detail = "请先修改初始密码。" if principal.must_change_password else "当前账号没有此操作权限。"
            raise HTTPException(403, detail)
        return principal
    return check


@router.get("/auth/me")
def me(principal: Principal = Depends(get_principal)):
    return principal.public()


@router.post("/auth/register", status_code=201)
def register(payload: RegistrationInput, store: Database = Depends(database)):
    email = payload.email.lower()
    if len(email) > 254:
        raise HTTPException(422, "邮箱长度不能超过 254 个字符。")
    user_id = str(uuid4())
    hashed = PASSWORDS.hash(payload.password)
    try:
        with store.transaction() as cur:
            cur.execute("SELECT id FROM `role` WHERE code = 'interviewer'")
            role = cur.fetchone()
            if not role:
                raise HTTPException(503, "面试官角色尚未初始化。")
            cur.execute("""
                INSERT INTO `user` (id, username, email, password_hash, must_change_password)
                VALUES (%s, %s, %s, %s, FALSE)
            """, (user_id, payload.username, email, hashed))
            cur.execute("INSERT INTO user_role (user_id, role_id) VALUES (%s, %s)", (user_id, role["id"]))
    except IntegrityError as exc:
        if exc.args[0] == 1062:
            raise HTTPException(409, "邮箱或用户名已被使用。") from None
        raise
    return {"ok": True}


@router.post("/auth/login")
def login(payload: LoginInput, request: Request, response: Response, store: Database = Depends(database)):
    identifier = payload.username
    uses_email = "@" in identifier
    if uses_email:
        try:
            _, identifier = validate_email(identifier)
        except ValueError:
            raise HTTPException(401, "账号或密码不正确。") from None
    with store.transaction() as cur:
        if uses_email:
            cur.execute("SELECT id, password_hash, active FROM `user` WHERE email = %s", (identifier.lower(),))
        else:
            cur.execute("SELECT id, password_hash, active FROM `user` WHERE username = %s", (identifier,))
        user = cur.fetchone()
    if not verify_password(user["password_hash"] if user else DUMMY_HASH, payload.password) or not user or not user["active"]:
        raise HTTPException(401, "账号或密码不正确。")
    token = secrets.token_urlsafe(32)
    with store.transaction() as cur:
        cur.execute("SELECT active, password_hash FROM `user` WHERE id = %s FOR UPDATE", (user["id"],))
        fresh = cur.fetchone()
        if not fresh or not fresh["active"] or fresh["password_hash"] != user["password_hash"]:
            raise HTTPException(401, "请重新登录。")
        previous = request.cookies.get(AUTH_COOKIE)
        if previous:
            cur.execute("UPDATE auth_session SET revoked_at = UTC_TIMESTAMP(6) WHERE token_hash = %s",
                        (digest(previous),))
        cur.execute("""
            INSERT INTO auth_session (token_hash, user_id, expires_at)
            VALUES (%s, %s, UTC_TIMESTAMP(6) + INTERVAL 12 HOUR)
        """, (digest(token), user["id"]))
    set_cookie(request, response, AUTH_COOKIE, token, 60 * 60 * 12)
    return {"ok": True}


@router.post("/auth/logout")
def logout(request: Request, response: Response, _: Principal = Depends(get_principal),
           store: Database = Depends(database)):
    with store.transaction() as cur:
        cur.execute("UPDATE auth_session SET revoked_at = UTC_TIMESTAMP(6) WHERE token_hash = %s",
                    (digest(request.cookies[AUTH_COOKIE]),))
    response.delete_cookie(AUTH_COOKIE)
    return {"ok": True}


@router.post("/auth/password")
def change_password(payload: PasswordChange, request: Request, principal: Principal = Depends(get_principal),
                    store: Database = Depends(database)):
    if payload.current_password == payload.new_password:
        raise HTTPException(422, "新密码须与当前密码不同。")
    with store.transaction() as cur:
        cur.execute("SELECT active, password_hash FROM `user` WHERE id = %s FOR UPDATE", (principal.user_id,))
        user = cur.fetchone()
        if not user or not user["active"] or not verify_password(user["password_hash"], payload.current_password):
            raise HTTPException(401, "当前密码不正确。")
        cur.execute("""
            UPDATE `user` SET password_hash = %s, must_change_password = FALSE WHERE id = %s
        """, (PASSWORDS.hash(payload.new_password), principal.user_id))
        cur.execute("""
            UPDATE auth_session SET revoked_at = UTC_TIMESTAMP(6) WHERE user_id = %s AND token_hash <> %s
        """, (principal.user_id, digest(request.cookies[AUTH_COOKIE])))
    return {"ok": True}


manage_rbac = require("rbac:manage")


def assigned_roles(cur, codes: list[str]) -> list[str]:
    if not codes:
        return []
    unique_codes = set(codes)
    cur.execute("SELECT id, code FROM `role` WHERE code IN %s AND code <> 'visitor'", (tuple(unique_codes),))
    roles = cur.fetchall()
    if {row["code"] for row in roles} != unique_codes:
        raise HTTPException(422, "包含不可分配的角色。")
    return [row["id"] for row in roles]


def ensure_admin(cur):
    cur.execute("""
        SELECT u.id FROM `user` u JOIN user_role ur ON ur.user_id = u.id
        JOIN `role` r ON r.id = ur.role_id WHERE r.code = 'admin' AND u.active = TRUE LIMIT 1
    """)
    if not cur.fetchone():
        raise HTTPException(409, "至少需要保留一个可用管理员。")


@router.get("/admin/users")
def list_users(_: Principal = Depends(manage_rbac), store: Database = Depends(database)):
    with store.transaction() as cur:
        cur.execute("""
            SELECT u.id, u.username, u.active, u.must_change_password, r.code FROM `user` u
            LEFT JOIN user_role ur ON u.id = ur.user_id LEFT JOIN `role` r ON r.id = ur.role_id
            ORDER BY u.username, r.code
        """)
        users = {}
        for row in cur.fetchall():
            code = row.pop("code")
            user = users.setdefault(row["id"], {
                **row, "active": bool(row["active"]), "must_change_password": bool(row["must_change_password"]), "roles": [],
            })
            if code:
                user["roles"].append(code)
    return list(users.values())


@router.post("/admin/users", status_code=201)
def create_user(payload: NewUser, _: Principal = Depends(manage_rbac), store: Database = Depends(database)):
    user_id = str(uuid4())
    hashed = PASSWORDS.hash(payload.password)
    try:
        with store.transaction() as cur:
            roles = assigned_roles(cur, payload.roles)
            cur.execute("INSERT INTO `user` (id, username, password_hash) VALUES (%s, %s, %s)",
                        (user_id, payload.username, hashed))
            if roles:
                cur.executemany("INSERT INTO user_role (user_id, role_id) VALUES (%s, %s)",
                                [(user_id, role) for role in roles])
    except IntegrityError as exc:
        if exc.args[0] == 1062:
            raise HTTPException(409, "用户名已存在。") from None
        raise
    return {"id": user_id}


@router.patch("/admin/users/{user_id}")
def update_user(user_id: str, payload: UserStatus, _: Principal = Depends(manage_rbac),
                store: Database = Depends(database)):
    with store.transaction() as cur:
        cur.execute("SELECT id FROM `role` WHERE code = 'admin' FOR UPDATE")
        cur.execute("SELECT id FROM `user` WHERE id = %s FOR UPDATE", (user_id,))
        if not cur.fetchone():
            raise HTTPException(404, "用户不存在。")
        cur.execute("UPDATE `user` SET active = %s WHERE id = %s", (payload.active, user_id))
        ensure_admin(cur)
        if not payload.active:
            cur.execute("UPDATE auth_session SET revoked_at = UTC_TIMESTAMP(6) WHERE user_id = %s", (user_id,))
    return {"ok": True}


@router.put("/admin/users/{user_id}/roles")
def update_user_roles(user_id: str, payload: RoleAssignments, _: Principal = Depends(manage_rbac),
                      store: Database = Depends(database)):
    with store.transaction() as cur:
        cur.execute("SELECT id FROM `role` WHERE code = 'admin' FOR UPDATE")
        roles = assigned_roles(cur, payload.roles)
        cur.execute("SELECT id FROM `user` WHERE id = %s FOR UPDATE", (user_id,))
        if not cur.fetchone():
            raise HTTPException(404, "用户不存在。")
        cur.execute("DELETE FROM user_role WHERE user_id = %s", (user_id,))
        if roles:
            cur.executemany("INSERT INTO user_role (user_id, role_id) VALUES (%s, %s)",
                            [(user_id, role) for role in roles])
        ensure_admin(cur)
    return {"ok": True}


@router.get("/admin/roles")
def list_roles(_: Principal = Depends(manage_rbac), store: Database = Depends(database)):
    with store.transaction() as cur:
        cur.execute("""
            SELECT r.id, r.code, r.name, rr.resource_code FROM `role` r
            LEFT JOIN role_resource rr ON rr.role_id = r.id
            WHERE r.code <> 'visitor' ORDER BY r.code, rr.resource_code
        """)
        roles = {}
        for row in cur.fetchall():
            resource = row.pop("resource_code")
            role = roles.setdefault(row["id"], {**row, "resources": []})
            if resource:
                role["resources"].append(resource)
    return list(roles.values())


@router.post("/admin/roles", status_code=201)
def create_role(payload: NewRole, _: Principal = Depends(manage_rbac), store: Database = Depends(database)):
    if payload.code == "visitor":
        raise HTTPException(422, "该角色编码已保留。")
    role_id = str(uuid4())
    try:
        with store.transaction() as cur:
            cur.execute("INSERT INTO `role` (id, code, name) VALUES (%s, %s, %s)",
                        (role_id, payload.code, payload.name))
    except IntegrityError as exc:
        if exc.args[0] == 1062:
            raise HTTPException(409, "角色编码已存在。") from None
        raise
    return {"id": role_id}


@router.get("/admin/resources")
def list_resources(_: Principal = Depends(manage_rbac), store: Database = Depends(database)):
    with store.transaction() as cur:
        cur.execute("SELECT code, name FROM resource ORDER BY code")
        return cur.fetchall()


@router.put("/admin/roles/{role_id}/resources")
def update_resources(role_id: str, payload: ResourceAssignments, _: Principal = Depends(manage_rbac),
                     store: Database = Depends(database)):
    resources = set(payload.resources)
    if resources - RESOURCES.keys():
        raise HTTPException(422, "包含未知权限。")
    with store.transaction() as cur:
        cur.execute("SELECT code FROM `role` WHERE id = %s FOR UPDATE", (role_id,))
        role = cur.fetchone()
        if not role or role["code"] == "visitor":
            raise HTTPException(404, "角色不存在。")
        if role["code"] == "admin" and "rbac:manage" not in resources:
            raise HTTPException(409, "管理员角色须保留权限管理能力。")
        cur.execute("DELETE FROM role_resource WHERE role_id = %s", (role_id,))
        if resources:
            cur.executemany("INSERT INTO role_resource (role_id, resource_code) VALUES (%s, %s)",
                            [(role_id, resource) for resource in sorted(resources)])
    return {"ok": True}
