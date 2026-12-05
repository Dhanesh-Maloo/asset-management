from fastapi import FastAPI, APIRouter, HTTPException, Depends, status, Request, Response, UploadFile, File, Query
from fastapi.responses import StreamingResponse, RedirectResponse
import hashlib
import secrets
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
import asyncio
import time
import contextvars
from pathlib import Path
from pydantic import BaseModel, Field, EmailStr, field_validator, ConfigDict, TypeAdapter
from typing import Dict, List, Optional
import uuid
import re
import email_templates
import mailer
import notifications
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime, timezone, timedelta
import jwt
from passlib.context import CryptContext
from enum import Enum
import httpx

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# Validate required environment variables on startup
def _validate_env():
    required = ["MONGO_URL", "DB_NAME", "JWT_SECRET"]
    missing = [v for v in required if not os.environ.get(v)]
    if missing:
        raise RuntimeError(f"Missing required environment variables: {', '.join(missing)}")
    weak_secrets = ("your-secret-key-change-in-production", "change-this-to-a-long-random-string", "")
    if os.environ.get("JWT_SECRET", "") in weak_secrets:
        raise RuntimeError("JWT_SECRET is weak or default. Please set a strong random secret in .env")

_validate_env()

# MongoDB connection
mongo_url = os.environ['MONGO_URL']
# minPoolSize keeps a few connections open so a request after a quiet spell does not wait for a new handshake to Atlas
client = AsyncIOMotorClient(mongo_url, minPoolSize=5, maxPoolSize=50, maxIdleTimeMS=300000)
db = client[os.environ['DB_NAME']]

# Security
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
security = HTTPBearer(auto_error=False)
JWT_SECRET = os.environ.get('JWT_SECRET', 'your-secret-key-change-in-production')
JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = 24

# Email: see mailer.py (Zoho ZeptoMail). Env vars: ZEPTOMAIL_TOKEN, ZEPTOMAIL_API_URL.
FRONTEND_URL = os.environ.get('FRONTEND_URL', 'http://localhost:3000')
BACKEND_URL = os.environ.get('BACKEND_URL', 'http://localhost:8000')

# PayU payment gateway
PAYU_KEY = os.environ.get('PAYU_KEY', '')
PAYU_SALT = os.environ.get('PAYU_SALT', '')
PAYU_ENV = os.environ.get('PAYU_ENV', 'test')
PAYU_URL = "https://secure.payu.in/_payment" if PAYU_ENV == 'production' else "https://test.payu.in/_payment"

_cors_env = os.environ.get('CORS_ORIGINS', '')
CORS_ORIGINS = [o.strip() for o in _cors_env.split(',') if o.strip()] or [FRONTEND_URL, 'http://localhost:3000']
# Always allow the production Vercel deployment regardless of env var
for _vercel_origin in ['https://asset-management-delta-ochre.vercel.app', 'http://localhost:3000']:
    if _vercel_origin not in CORS_ORIGINS:
        CORS_ORIGINS.append(_vercel_origin)

# Google OAuth (direct) configuration
GOOGLE_CLIENT_ID = os.environ.get('GOOGLE_CLIENT_ID', '')
GOOGLE_CLIENT_SECRET = os.environ.get('GOOGLE_CLIENT_SECRET', '')
GOOGLE_REDIRECT_URI = os.environ.get('GOOGLE_REDIRECT_URI', '')

# Exchange rate cache (refreshed every hour)
_exchange_rates_cache: dict = {"rates": None, "fetched_at": None}

# Enums
class UserRole(str, Enum):
    SUPER_ADMIN = "super_admin"
    TENANT_ADMIN = "tenant_admin"
    ASSET_MANAGER = "asset_manager"
    HELPDESK_AGENT = "helpdesk_agent"
    EMPLOYEE = "employee"

class AssetStatus(str, Enum):
    AVAILABLE = "available"
    ASSIGNED = "assigned"
    IN_USE = "in_use"
    UNDER_MAINTENANCE = "under_maintenance"
    DISPOSED = "disposed"
    CHECKED_OUT = "checked_out"

class MaintenanceStatus(str, Enum):
    SCHEDULED = "scheduled"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    OVERDUE = "overdue"

class DepreciationMethod(str, Enum):
    STRAIGHT_LINE = "straight_line"
    DECLINING_BALANCE = "declining_balance"
    NO_DEPRECIATION = "no_depreciation"

class OrderStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    FULFILLED = "fulfilled"

class TicketStatus(str, Enum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"
    CLOSED = "closed"

class TicketPriority(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

class GroupType(str, Enum):
    ADMIN_GROUP = "admin_group"
    USER_GROUP = "user_group"

class ApprovalStage(str, Enum):
    MAKER = "maker"
    CHECKER = "checker"
    APPROVER = "approver"

class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"

# Models

class SubscriptionTier(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    slug: str
    description: str = ""
    sort_order: int = 0
    is_default: bool = False
    price_monthly: float = 0.0
    currency: str = "INR"
    limits: dict = Field(default_factory=lambda: {
        "max_users": 3,
        "max_assets": 10,
        "max_orders_per_month": 5,
        "max_tickets_per_month": 10,
    })
    allowed_features: List[str] = ["products", "orders", "assets", "tickets"]
    highlights: List[str] = []
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class SubscriptionTierCreate(BaseModel):
    name: str
    slug: str
    description: str = ""
    sort_order: int = 0
    is_default: bool = False
    price_monthly: float = 0.0
    currency: str = "INR"
    limits: dict = Field(default_factory=lambda: {
        "max_users": 3,
        "max_assets": 10,
        "max_orders_per_month": 5,
        "max_tickets_per_month": 10,
    })
    allowed_features: List[str] = ["products", "orders", "assets", "tickets"]
    highlights: List[str] = []

class SubscriptionTierUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    sort_order: Optional[int] = None
    is_default: Optional[bool] = None
    price_monthly: Optional[float] = None
    currency: Optional[str] = None
    limits: Optional[dict] = None
    allowed_features: Optional[List[str]] = None
    highlights: Optional[List[str]] = None

class Tenant(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    domain: str
    subdomain: str = ""
    custom_domain: str = ""
    logo_url: str = ""
    primary_color: str = "#4F46E5"
    secondary_color: str = "#F1F5F9"
    company_name: str = ""
    enabled_features: List[str] = ["products", "orders", "assets", "tickets", "users", "groups", "workflows"]
    settings: dict = {}
    status: str = "active"
    subscription_tier_id: Optional[str] = None
    subscription_started_at: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class TenantCreate(BaseModel):
    name: str
    domain: str
    subdomain: str = ""
    custom_domain: str = ""
    company_name: str = ""

class TenantUpdate(BaseModel):
    logo_url: Optional[str] = None
    primary_color: Optional[str] = None
    secondary_color: Optional[str] = None
    company_name: Optional[str] = None
    enabled_features: Optional[List[str]] = None
    settings: Optional[dict] = None
    slack_webhook_url: Optional[str] = None
    subdomain: Optional[str] = None

class User(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    email: EmailStr
    name: str
    first_name: str = ""
    last_name: str = ""
    employee_id: Optional[str] = None
    role: UserRole
    tenant_id: Optional[str] = None
    group_id: Optional[str] = None
    department_id: Optional[str] = None
    permissions: List[str] = []
    status: str = "active"
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class UserCreate(BaseModel):
    email: EmailStr
    password: str
    first_name: str = Field(..., min_length=1, max_length=100)
    last_name: str = Field(..., min_length=1, max_length=100)
    employee_id: Optional[str] = Field(None, max_length=50)
    role: UserRole
    tenant_id: Optional[str] = None
    group_id: Optional[str] = None

class UserListItem(User):
    has_password: bool = False

class EmployeeCreate(BaseModel):
    """Admin-created employee. Password is optional; the employee can set one later via reset link."""
    email: EmailStr
    password: Optional[str] = None
    first_name: str = Field(..., min_length=1, max_length=100)
    last_name: str = Field(..., min_length=1, max_length=100)
    employee_id: Optional[str] = Field(None, max_length=50)
    role: UserRole = UserRole.EMPLOYEE
    tenant_id: Optional[str] = None
    group_id: Optional[str] = None

class AdminSetPassword(BaseModel):
    new_password: str

class AdminSetEmail(BaseModel):
    email: EmailStr

class Group(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    group_type: GroupType
    tenant_id: str
    permissions: List[str] = []
    description: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class GroupCreate(BaseModel):
    name: str
    group_type: GroupType
    tenant_id: str
    permissions: List[str] = []
    description: str = ""

class ApprovalWorkflow(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tenant_id: str
    entity_type: str
    requires_checker: bool = True
    requires_approver: bool = True
    min_value_threshold: float = 0.0
    checker_group_id: Optional[str] = None
    approver_group_id: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class ApprovalWorkflowCreate(BaseModel):
    tenant_id: str
    entity_type: str
    requires_checker: bool = True
    requires_approver: bool = True
    min_value_threshold: float = 0.0
    checker_group_id: Optional[str] = None
    approver_group_id: Optional[str] = None

class ApprovalHistory(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    entity_id: str
    entity_type: str
    stage: ApprovalStage
    status: ApprovalStatus
    approved_by: str
    comments: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class Product(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    category: str
    description: str
    specs: dict = {}
    image_url: str = ""
    stock: int = 0
    price: float = 0.0
    # Price exactly as entered, in the tenant's own currency; avoids USD round-trip drift on display
    price_original: Optional[float] = None
    price_currency: Optional[str] = None
    tenant_id: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class ProductCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    category: str = Field(..., min_length=1, max_length=100)
    description: str = Field("", max_length=2000)
    specs: dict = {}
    image_url: str = Field("", max_length=500)
    stock: int = Field(0, ge=0)
    price: float = Field(0.0, ge=0, description="Optional; 0 means no price recorded")
    tenant_id: Optional[str] = None

class ProductUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    category: Optional[str] = Field(None, min_length=1, max_length=100)
    description: Optional[str] = Field(None, max_length=2000)
    image_url: Optional[str] = Field(None, max_length=500)
    stock: Optional[int] = Field(None, ge=0)
    price: Optional[float] = Field(None, ge=0)

class Order(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tenant_id: str
    user_id: str
    product_id: str
    quantity: int
    delivery_notes: str = ""
    status: OrderStatus = OrderStatus.PENDING
    approval_stage: Optional[ApprovalStage] = None
    checker_approved_by: Optional[str] = None
    checker_approved_date: Optional[str] = None
    approver_approved_by: Optional[str] = None
    approver_approved_date: Optional[str] = None
    approved_by: Optional[str] = None
    approval_date: Optional[str] = None
    rejection_reason: str = ""
    dispatched_asset_id: Optional[str] = None
    dispatched_asset_tag: Optional[str] = None
    dispatched_at: Optional[str] = None
    dispatched_by: Optional[str] = None
    dispatched_location: Optional[str] = None
    received_at: Optional[str] = None
    received_by: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class OrderCreate(BaseModel):
    product_id: str
    quantity: int = 1
    delivery_notes: str = ""

class OrderUpdate(BaseModel):
    status: OrderStatus

class OrderDispatch(BaseModel):
    asset_id: Optional[str] = None
    location: str = Field("", max_length=300)  # where the unit is being sent (location name or address)

class Asset(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    asset_tag: str
    product_id: str
    serial_number: str
    tenant_id: str
    status: AssetStatus = AssetStatus.AVAILABLE
    assigned_to: Optional[str] = None
    assigned_date: Optional[str] = None
    location: str = ""
    
    # Warranty tracking
    purchase_date: Optional[str] = None
    warranty_start_date: Optional[str] = None
    warranty_end_date: Optional[str] = None
    warranty_provider: str = ""
    
    # Depreciation tracking
    purchase_price: float = 0.0
    depreciation_method: DepreciationMethod = DepreciationMethod.STRAIGHT_LINE
    depreciation_rate: float = 20.0
    salvage_value: float = 0.0
    current_value: float = 0.0
    
    # Checkout tracking
    checked_out_to: Optional[str] = None
    checkout_date: Optional[str] = None
    expected_return_date: Optional[str] = None
    actual_return_date: Optional[str] = None

    department_id: Optional[str] = None
    expiry_date: Optional[str] = None
    is_demo: bool = False

    # Condition and free-text notes
    grade: str = ""
    description: str = ""
    remarks: str = ""
    # Last holder before the current one. Maintained by assign/retrieve, never entered by hand.
    previous_owner: Optional[str] = None

    # Lease tracking
    is_leased: bool = False
    lessor_name: str = ""
    lease_start_date: Optional[str] = None
    lease_end_date: Optional[str] = None
    monthly_lease_payment: float = 0.0

    # Disposal tracking
    disposal_date: Optional[str] = None
    disposal_method: str = ""
    disposal_notes: str = ""
    sale_proceeds: float = 0.0

    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class AssetDetail(Asset):
    """Single-asset response: adds the photo data URL, kept off list responses because it is large."""
    photo_url: Optional[str] = None

class AssetCreate(BaseModel):
    asset_tag: str = Field(..., min_length=1, max_length=100)
    product_id: str
    serial_number: str = Field(..., min_length=1, max_length=100)
    tenant_id: str
    location: str = Field(..., min_length=1, max_length=200)
    purchase_date: Optional[str] = None
    warranty_start_date: Optional[str] = None
    warranty_end_date: Optional[str] = None
    warranty_provider: str = ""
    purchase_price: float = 0.0
    grade: str = Field("", max_length=20)
    description: str = Field("", max_length=2000)
    remarks: str = Field("", max_length=2000)
    depreciation_method: DepreciationMethod = DepreciationMethod.STRAIGHT_LINE
    depreciation_rate: float = 20.0
    salvage_value: float = 0.0
    expiry_date: Optional[str] = None
    is_demo: bool = False
    is_leased: bool = False
    lessor_name: str = ""
    lease_start_date: Optional[str] = None
    lease_end_date: Optional[str] = None
    monthly_lease_payment: float = 0.0

class AssetAssign(BaseModel):
    assigned_to: str

class AssetUpdate(BaseModel):
    status: Optional[AssetStatus] = None
    location: Optional[str] = None
    serial_number: Optional[str] = None
    asset_tag: Optional[str] = None
    purchase_date: Optional[str] = None
    warranty_start_date: Optional[str] = None
    warranty_end_date: Optional[str] = None
    warranty_provider: Optional[str] = None
    purchase_price: Optional[float] = None
    grade: Optional[str] = Field(None, max_length=20)
    description: Optional[str] = Field(None, max_length=2000)
    remarks: Optional[str] = Field(None, max_length=2000)
    depreciation_method: Optional[DepreciationMethod] = None
    depreciation_rate: Optional[float] = None
    salvage_value: Optional[float] = None
    expiry_date: Optional[str] = None
    department_id: Optional[str] = None
    is_leased: Optional[bool] = None
    lessor_name: Optional[str] = None
    lease_start_date: Optional[str] = None
    lease_end_date: Optional[str] = None
    monthly_lease_payment: Optional[float] = None

class Ticket(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    ticket_number: str
    tenant_id: str
    created_by: str
    assigned_to: Optional[str] = None
    title: str
    description: str
    priority: TicketPriority = TicketPriority.MEDIUM
    status: TicketStatus = TicketStatus.OPEN
    category: str = "general"
    asset_id: Optional[str] = None
    asset_tag: str = ""
    sla_due_at: Optional[str] = None
    resolved_at: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class TicketCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    description: str = Field(..., min_length=1, max_length=5000)
    priority: TicketPriority = TicketPriority.MEDIUM
    category: str = Field("general", max_length=100)
    asset_id: Optional[str] = Field(None, max_length=100)

class TicketUpdate(BaseModel):
    status: Optional[TicketStatus] = None
    assigned_to: Optional[str] = None
    priority: Optional[TicketPriority] = None

class AssetHistory(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    asset_id: str
    action: str
    performed_by: str
    date: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    notes: str = ""
    # Holder tracking: who the asset moved from / to (null when going to/from the store)
    from_user_id: Optional[str] = None
    from_user_name: Optional[str] = None
    to_user_id: Optional[str] = None
    to_user_name: Optional[str] = None

async def _assert_user_in_tenant(user_id: Optional[str], tenant_id: Optional[str], label: str = "User") -> None:
    """A referenced user must belong to the same tenant (blocks cross-tenant references)."""
    if not user_id:
        return
    u = await db.users.find_one({"id": user_id}, {"_id": 0, "tenant_id": 1})
    if not u or u.get("tenant_id") != tenant_id:
        raise HTTPException(status_code=400, detail=f"{label} not found in this organization")

async def _assert_department_in_tenant(dept_id: Optional[str], tenant_id: Optional[str]) -> None:
    if not dept_id:
        return
    d = await db.departments.find_one({"id": dept_id}, {"_id": 0, "tenant_id": 1})
    if not d or d.get("tenant_id") != tenant_id:
        raise HTTPException(status_code=400, detail="Department not found in this organization")

async def _assert_product_visible(product_id: Optional[str], tenant_id: Optional[str]) -> None:
    """Product must be the tenant's own or a global catalog product (tenant_id None/empty)."""
    p = await db.products.find_one({"id": product_id, "is_deleted": {"$ne": True}}, {"_id": 0, "tenant_id": 1})
    if not p or p.get("tenant_id") not in (None, "", tenant_id):
        raise HTTPException(status_code=400, detail="Product not found")

async def _validate_tenant_ref(tenant_id: Optional[str]) -> None:
    """Reject blank/'default'/unknown tenant ids so setup records can never be created under no company."""
    if not tenant_id or tenant_id == "default":
        raise HTTPException(status_code=400, detail="Please choose a company for this record")
    if not await db.tenants.find_one({"id": tenant_id}, {"_id": 0, "id": 1}):
        raise HTTPException(status_code=400, detail="Company not found")

async def _next_ticket_number(tenant_id: str) -> str:
    """Atomic per-tenant ticket counter (numbers are never reused after a delete)."""
    from pymongo import ReturnDocument
    key = f"ticket:{tenant_id}"
    if not await db.counters.find_one({"_id": key}, {"_id": 1}):
        top = await db.tickets.count_documents({"tenant_id": tenant_id})
        async for t in db.tickets.find({"tenant_id": tenant_id}, {"_id": 0, "ticket_number": 1}):
            digits = re.sub(r"\D", "", t.get("ticket_number") or "")
            if digits:
                top = max(top, int(digits))
        await db.counters.update_one({"_id": key}, {"$setOnInsert": {"seq": top}}, upsert=True)
    doc = await db.counters.find_one_and_update({"_id": key}, {"$inc": {"seq": 1}}, return_document=ReturnDocument.AFTER)
    return f"TKT-{doc['seq']:05d}"

async def _holder_of(asset: dict) -> Optional[str]:
    """Current holder id of an asset: checked-out person wins over assignee."""
    if asset.get("status") == "checked_out" and asset.get("checked_out_to"):
        return asset["checked_out_to"]
    return asset.get("assigned_to")

async def _user_names(user_ids: List[str]) -> Dict[str, str]:
    """Map user id -> display name for the given ids (missing ids are omitted)."""
    ids = list({i for i in user_ids if i})
    if not ids:
        return {}
    users = await db.users.find({"id": {"$in": ids}}, {"_id": 0, "id": 1, "name": 1, "email": 1}).to_list(len(ids))
    return {u["id"]: u.get("name") or u.get("email") or u["id"] for u in users}

async def _record_history(asset_id: str, action: str, performed_by: str, notes: str = "",
                          from_user_id: Optional[str] = None, to_user_id: Optional[str] = None) -> None:
    """Insert an asset history entry, resolving holder names so the timeline never shows raw ids."""
    names = await _user_names([from_user_id, to_user_id])
    await db.asset_history.insert_one(AssetHistory(
        asset_id=asset_id, action=action, performed_by=performed_by, notes=notes,
        from_user_id=from_user_id, from_user_name=names.get(from_user_id) if from_user_id else None,
        to_user_id=to_user_id, to_user_name=names.get(to_user_id) if to_user_id else None,
    ).model_dump())

class Department(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    description: str = ""
    tenant_id: str
    budget: float = 0.0
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class DepartmentCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: str = Field("", max_length=500)
    tenant_id: str
    budget: float = 0.0

class DepartmentUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=100)
    description: Optional[str] = Field(None, max_length=500)
    budget: Optional[float] = None

class MaintenanceSchedule(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    asset_id: str
    tenant_id: str
    title: str
    description: str = ""
    scheduled_date: str
    completed_date: Optional[str] = None
    status: MaintenanceStatus = MaintenanceStatus.SCHEDULED
    assigned_to: Optional[str] = None
    maintenance_type: str = "preventive"
    cost: float = 0.0
    notes: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class MaintenanceScheduleCreate(BaseModel):
    asset_id: str
    title: str
    description: str = ""
    scheduled_date: str
    assigned_to: Optional[str] = None
    maintenance_type: str = "preventive"

class MaintenanceScheduleUpdate(BaseModel):
    status: Optional[MaintenanceStatus] = None
    completed_date: Optional[str] = None
    cost: Optional[float] = None
    notes: Optional[str] = None

class MaintenanceComplete(BaseModel):
    cost: float = 0.0
    notes: str = ""
    recurrence_days: int = 0

class AssetCheckout(BaseModel):
    checked_out_to: str
    expected_return_date: str

class AssetReturn(BaseModel):
    condition_notes: str = ""
    return_condition: str = "good"  # good, fair, damaged
    daily_fine_rate: float = 0.0   # fine per day for late returns

# ── New Models ──────────────────────────────────────────────────────────────

class Location(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    building: str = ""
    floor: str = ""
    room: str = ""
    tenant_id: str
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class LocationCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    building: str = Field("", max_length=100)
    floor: str = Field("", max_length=50)
    room: str = Field("", max_length=100)
    tenant_id: str

class LocationUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=200)
    building: Optional[str] = Field(None, max_length=100)
    floor: Optional[str] = Field(None, max_length=50)
    room: Optional[str] = Field(None, max_length=100)

class Vendor(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    contact_name: str = ""
    email: str = ""
    phone: str = ""
    website: str = ""
    category: str = ""
    tenant_id: str
    notes: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class VendorCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    contact_name: str = Field("", max_length=100)
    email: str = Field("", max_length=200)
    phone: str = Field("", max_length=50)
    website: str = Field("", max_length=300)
    category: str = Field("", max_length=100)
    tenant_id: str
    notes: str = Field("", max_length=1000)

class VendorUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=200)
    contact_name: Optional[str] = Field(None, max_length=100)
    email: Optional[str] = Field(None, max_length=200)
    phone: Optional[str] = Field(None, max_length=50)
    website: Optional[str] = Field(None, max_length=300)
    category: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = Field(None, max_length=1000)

class SoftwareLicense(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    vendor: str = ""
    license_key: str = ""
    seats_total: int = 1
    seats_used: int = 0
    purchase_date: Optional[str] = None
    expiry_date: Optional[str] = None
    cost: float = 0.0
    license_type: str = "perpetual"
    tenant_id: str
    notes: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class LicenseCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    vendor: str = Field("", max_length=200)
    license_key: str = Field("", max_length=500)
    seats_total: int = Field(1, ge=1)
    seats_used: int = Field(0, ge=0)
    purchase_date: Optional[str] = None
    expiry_date: Optional[str] = None
    cost: float = 0.0
    license_type: str = Field("perpetual", max_length=50)
    tenant_id: str
    notes: str = Field("", max_length=1000)

class LicenseUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=200)
    vendor: Optional[str] = Field(None, max_length=200)
    license_key: Optional[str] = Field(None, max_length=500)
    seats_total: Optional[int] = None
    seats_used: Optional[int] = None
    purchase_date: Optional[str] = None
    expiry_date: Optional[str] = None
    cost: Optional[float] = None
    license_type: Optional[str] = None
    notes: Optional[str] = Field(None, max_length=1000)

class AssetReservation(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    asset_id: str
    reserved_by: str
    tenant_id: str
    start_date: str
    end_date: str
    purpose: str = ""
    status: str = "pending"  # pending, approved, rejected, cancelled, completed
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class ReservationCreate(BaseModel):
    asset_id: str
    start_date: str
    end_date: str
    purpose: str = Field("", max_length=500)

class ApiKey(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    tenant_id: Optional[str] = None
    name: str
    key: str = Field(default_factory=lambda: "ak_" + str(uuid.uuid4()).replace("-", ""))
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    last_used_at: Optional[str] = None
    is_active: bool = True

class ApiKeyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)

class InviteToken(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    token: str = Field(default_factory=lambda: str(uuid.uuid4()))
    email: str
    role: str = "employee"
    tenant_id: Optional[str] = None
    invited_by: str
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    expires_at: str = Field(default_factory=lambda: (datetime.now(timezone.utc) + timedelta(days=7)).isoformat())
    accepted: bool = False

class InviteCreate(BaseModel):
    email: EmailStr
    role: str = "employee"
    tenant_id: Optional[str] = None

class InviteAccept(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    password: str = Field(..., min_length=12)

class TicketComment(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    ticket_id: str
    author_id: str
    author_name: str = ""
    content: str
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class TicketCommentCreate(BaseModel):
    content: str = Field(..., min_length=1, max_length=2000)

class AssetTransfer(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    asset_id: str
    asset_tag: str = ""
    from_user_id: str
    to_user_id: str
    requested_by: str
    tenant_id: str
    reason: str = ""
    status: str = "pending"  # pending, approved, rejected, completed
    approved_by: Optional[str] = None
    approved_at: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class TransferCreate(BaseModel):
    asset_id: str
    to_user_id: str
    reason: str = Field("", max_length=500)

class CustomField(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tenant_id: str
    field_name: str
    field_label: str
    field_type: str = "text"  # text, number, date, select
    options: List[str] = []
    required: bool = False
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class CustomFieldCreate(BaseModel):
    tenant_id: str
    field_name: str = Field(..., min_length=1, max_length=50)
    field_label: str = Field(..., min_length=1, max_length=100)
    field_type: str = Field("text", pattern="^(text|number|date|select)$")
    options: List[str] = []
    required: bool = False

class BulkAssetUpdate(BaseModel):
    ids: List[str]
    status: Optional[AssetStatus] = None
    location: Optional[str] = None
    department_id: Optional[str] = None

class BulkAssetDispatch(BaseModel):
    ids: List[str]
    assigned_to: str
    notes: str = Field("", max_length=1000)
    location: str = Field("", max_length=300)  # where the units are being sent (location name or address)

class AssetDispose(BaseModel):
    disposal_method: str = Field(..., description="sold, scrapped, donated, or other")
    disposal_date: str
    disposal_notes: str = Field("", max_length=1000)
    sale_proceeds: float = 0.0

class AssetDocument(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    asset_id: str
    tenant_id: str
    document_type: str = "other"  # invoice, warranty, amc, insurance, other
    filename: str
    file_data: str  # base64 data URL
    file_content_type: str = "application/pdf"
    file_size: int = 0
    uploaded_by: str = ""
    notes: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class AMCContract(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    asset_id: str
    tenant_id: str
    vendor_name: str
    contract_number: str = ""
    start_date: str
    end_date: str
    annual_cost: float = 0.0
    renewal_reminder_days: int = 30
    notes: str = ""
    status: str = "active"
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class AMCContractCreate(BaseModel):
    vendor_name: str = Field(..., min_length=1, max_length=200)
    contract_number: str = Field("", max_length=100)
    start_date: str
    end_date: str
    annual_cost: float = 0.0
    renewal_reminder_days: int = 30
    notes: str = Field("", max_length=1000)

class AMCContractUpdate(BaseModel):
    vendor_name: Optional[str] = None
    contract_number: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    annual_cost: Optional[float] = None
    renewal_reminder_days: Optional[int] = None
    notes: Optional[str] = None
    status: Optional[str] = None

class ProfileUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str

class Invoice(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tenant_id: str
    amount: float
    currency: str = "USD"
    status: str = "pending"  # pending, paid, overdue
    period_start: str
    period_end: str
    description: str
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    paid_at: Optional[str] = None

class InvoiceCreate(BaseModel):
    amount: float = Field(..., gt=0)
    currency: str = "USD"
    status: str = "pending"
    period_start: str
    period_end: str
    description: str = Field(..., min_length=1, max_length=300)

class InvoiceUpdate(BaseModel):
    status: Optional[str] = None
    paid_at: Optional[str] = None
    amount: Optional[float] = None

# Helper functions
def hash_password(password: str) -> str:
    return pwd_context.hash(password)

def verify_password(plain_password: str, hashed_password: str) -> bool:
    # Employees created without a password have no hash; they cannot log in until one is set.
    if not hashed_password:
        return False
    return pwd_context.verify(plain_password, hashed_password)

def create_access_token(data: dict) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, JWT_SECRET, algorithm=JWT_ALGORITHM)
    return encoded_jwt

# Every request has to know who is calling. Asking the database each time costs a full round trip (~0.2 s when
# the database is remote), so the signed-in user is remembered briefly. A role change or deactivation can
# therefore take up to this many seconds to apply; deleting a user or editing a profile clears the entry at once.
_USER_CACHE_TTL_SECONDS = 30
_USER_CACHE_MAX = 5000
_user_cache: dict = {}

def invalidate_user_cache(user_id: Optional[str] = None) -> None:
    """Forget one remembered user (or all of them) so the next request reads fresh data."""
    if user_id is None:
        _user_cache.clear()
    else:
        _user_cache.pop(user_id, None)

async def _user_by_id(user_id: str) -> Optional[User]:
    """The signed-in user, from memory if it was read in the last few seconds. Returns a copy, so callers can't alter the cache."""
    now = time.monotonic()
    hit = _user_cache.get(user_id)
    if hit and hit[0] > now:
        return hit[1].model_copy(deep=True)
    doc = await db.users.find_one({"id": user_id}, {"_id": 0})
    if doc is None:
        _user_cache.pop(user_id, None)
        return None
    user = User(**doc)
    if user.status == "inactive":  # offboarded: existing tokens stop working straight away
        _user_cache.pop(user_id, None)
        return None
    if len(_user_cache) >= _USER_CACHE_MAX:
        _user_cache.clear()
    _user_cache[user_id] = (now + _USER_CACHE_TTL_SECONDS, user)
    return user.model_copy(deep=True)

async def get_current_user(credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)):
    if not credentials:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        token = credentials.credentials
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        user_id = payload.get("sub")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid authentication credentials")
        user = await _user_by_id(user_id)
        if user is None:
            raise HTTPException(status_code=401, detail="User not found")
        return user
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token has expired")
    except jwt.PyJWTError:
        # Try as API key
        token = credentials.credentials
        api_key = await db.api_keys.find_one({"key": token, "is_active": True}, {"_id": 0})
        if api_key:
            user = await db.users.find_one({"id": api_key["user_id"]}, {"_id": 0})
            if user and user.get("status") != "inactive":
                await db.api_keys.update_one(
                    {"key": token},
                    {"$set": {"last_used_at": datetime.now(timezone.utc).isoformat()}}
                )
                return User(**user)
        raise HTTPException(status_code=401, detail="Could not validate credentials")

async def get_current_user_hybrid(request: Request):
    """Support both JWT and OAuth session authentication.
    Priority: Bearer JWT > API key > OAuth session cookie.
    This ensures email/password login always wins over a leftover Google OAuth cookie.
    """
    # ── 1. Try Authorization Bearer header first ─────────────────────────────
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.replace("Bearer ", "")
        try:
            payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
            user_id = payload.get("sub")
            if user_id:
                user = await _user_by_id(user_id)
                if user:
                    return user
        except jwt.ExpiredSignatureError:
            raise HTTPException(status_code=401, detail="Token has expired")
        except jwt.PyJWTError:
            # Try as API key
            api_key = await db.api_keys.find_one({"key": token, "is_active": True}, {"_id": 0})
            if api_key:
                user = await db.users.find_one({"id": api_key["user_id"]}, {"_id": 0})
                if user and user.get("status") != "inactive":
                    await db.api_keys.update_one(
                        {"key": token},
                        {"$set": {"last_used_at": datetime.now(timezone.utc).isoformat()}}
                    )
                    return User(**user)

    # ── 2. Fall back to OAuth session cookie ────────────────────────────────
    session_token = request.cookies.get("session_token")
    if session_token:
        session = await db.user_sessions.find_one({"session_token": session_token}, {"_id": 0})
        if session:
            expires_at = session["expires_at"]
            if isinstance(expires_at, str):
                expires_at = datetime.fromisoformat(expires_at)
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if expires_at >= datetime.now(timezone.utc):
                user = await _user_by_id(session["user_id"])
                if user:
                    return user
            else:
                await db.user_sessions.delete_one({"session_token": session_token})

    raise HTTPException(status_code=401, detail="Not authenticated")

# ── Email helpers (transport in mailer.py, content in email_templates.py) ─────
async def send_reset_email(to_email: str, reset_token: str, user_name: str = "") -> bool:
    """Send the password-reset link. Returns False if the email could not be sent."""
    subject, html_body, text_body = email_templates.password_reset(user_name, f"{FRONTEND_URL}/reset-password?token={reset_token}")
    return await mailer.send_mail(to=to_email, name=user_name, subject=subject, html=html_body, text=text_body)


async def send_alert_email(to_email: str, subject: str, items: list, intro: str = "") -> bool:
    """Send an alert (expiring warranties/licences etc.) as a list of lines."""
    subject, html_body, text_body = email_templates.alert(subject, [str(i) for i in items], intro, FRONTEND_URL)
    return await mailer.send_mail(to=to_email, subject=subject, html=html_body, text=text_body)

# ── Helper: Slack/Teams webhook notification ────────────────────────────────
async def send_slack_notification(webhook_url: str, title: str, items: list) -> bool:
    """Send a notification to a Slack/Teams incoming webhook."""
    if not webhook_url:
        return False
    text = f"*{title}*\n" + "\n".join(f"• {item}" for item in items[:20])
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(webhook_url, json={"text": text})
            return resp.status_code == 200
    except Exception as e:
        logging.error(f"Slack notification failed: {e}")
        return False

# ── Expiry tracking: warranties, licences, AMC contracts ────────────────────
EXPIRY_THRESHOLDS = (60, 30, 7)
EXPIRY_LABELS = {"warranty": "Warranty", "license": "Licence", "amc": "AMC"}

def _to_date(value):
    """Parse the date strings stored on assets/licences/contracts (ISO datetime or YYYY-MM-DD)."""
    if not value:
        return None
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").date()
        except ValueError:
            return None

def _expiry_severity(days_left: int) -> str:
    if days_left < 0:
        return "expired"
    if days_left <= 7:
        return "critical"
    if days_left <= 30:
        return "warning"
    return "notice"

async def _collect_expiring(tenant_id: Optional[str], days: int = 60, past_days: int = 30) -> list:
    """Warranties, licences and AMC contracts expiring within `days` (or expired within `past_days`), soonest first."""
    today = datetime.now(timezone.utc).date()
    tq = {"tenant_id": tenant_id} if tenant_id else {}
    items: list = []

    def add(kind, ref_id, title, subtitle, raw_date, tenant, link):
        d = _to_date(raw_date)
        if not d:
            return
        left = (d - today).days
        if -past_days <= left <= days:
            items.append({"kind": kind, "id": ref_id, "title": title, "subtitle": subtitle,
                          "expires_on": d.isoformat(), "days_left": left,
                          "severity": _expiry_severity(left), "link": link, "tenant_id": tenant})

    assets = await db.assets.find({**tq, "is_deleted": {"$ne": True}, "warranty_end_date": {"$nin": [None, ""]}},
                                  {"_id": 0, "id": 1, "asset_tag": 1, "product_id": 1, "warranty_end_date": 1,
                                   "warranty_provider": 1, "tenant_id": 1}).to_list(5000)
    pnames = {p["id"]: p.get("name", "") async for p in db.products.find(
        {"id": {"$in": list({a.get("product_id") for a in assets})}}, {"_id": 0, "id": 1, "name": 1})}
    for a in assets:
        add("warranty", a["id"], f"{a.get('asset_tag', '')} - {pnames.get(a.get('product_id'), 'Asset')}",
            a.get("warranty_provider") or "Warranty", a["warranty_end_date"], a.get("tenant_id"), f"/assets/{a['id']}")

    async for lic in db.licenses.find({**tq, "expiry_date": {"$nin": [None, ""]}}, {"_id": 0}):
        add("license", lic["id"], lic.get("name", "Licence"), lic.get("vendor") or "Software licence",
            lic["expiry_date"], lic.get("tenant_id"), "/licenses")

    contracts = await db.amc_contracts.find({**tq, "status": {"$nin": ["cancelled", "terminated"]}}, {"_id": 0}).to_list(5000)
    tags = {a["id"]: a.get("asset_tag", "") async for a in db.assets.find(
        {"id": {"$in": list({c["asset_id"] for c in contracts})}}, {"_id": 0, "id": 1, "asset_tag": 1})}
    for c in contracts:
        add("amc", c["id"], f"AMC - {c.get('vendor_name', '')}", f"Asset {tags.get(c['asset_id'], '')}".strip(),
            c.get("end_date"), c.get("tenant_id"), f"/assets/{c['asset_id']}")

    items.sort(key=lambda i: i["days_left"])
    return items

def _summarize_expiring(items: list) -> dict:
    live = [i for i in items if i["days_left"] >= 0]
    return {
        "warranty": sum(1 for i in live if i["kind"] == "warranty"),
        "license": sum(1 for i in live if i["kind"] == "license"),
        "amc": sum(1 for i in live if i["kind"] == "amc"),
        "expired": sum(1 for i in items if i["days_left"] < 0),
        "within_7": sum(1 for i in live if i["days_left"] <= 7),
        "within_30": sum(1 for i in live if i["days_left"] <= 30),
        "within_60": len(live),
    }

async def _over_used_licenses(tenant_id: Optional[str]) -> list:
    tq = {"tenant_id": tenant_id} if tenant_id else {}
    out = []
    async for lic in db.licenses.find(tq, {"_id": 0, "id": 1, "name": 1, "seats_total": 1, "seats_used": 1}):
        over = (lic.get("seats_used") or 0) - (lic.get("seats_total") or 0)
        if over > 0:
            out.append({**lic, "seats_over": over})
    return out

async def _send_expiry_alerts(tenant_admins: dict, tenant_slack: dict):
    """Email/Slack each tenant once per item when it first crosses 60 / 30 / 7 days, and once when it expires."""
    for tid in [t for t in tenant_admins if t != "__super__"]:
        items = await _collect_expiring(tid, max(EXPIRY_THRESHOLDS), past_days=7)
        fresh, keys = [], []
        for it in items:
            left = it["days_left"]
            bucket = 0 if left < 0 else min(t for t in EXPIRY_THRESHOLDS if left <= t)
            key = f"{it['kind']}:{it['id']}:{it['expires_on']}:{bucket}"
            if await db.expiry_alerts_sent.find_one({"key": key}, {"_id": 1}):
                continue
            when = f"expired {-left} day(s) ago" if left < 0 else f"expires in {left} day(s)"
            fresh.append(f"{EXPIRY_LABELS[it['kind']]}: {it['title']} - {when} ({it['expires_on']})")
            keys.append(key)
        if not fresh:
            continue
        for admin in tenant_admins.get(tid, []):
            await send_alert_email(admin["email"], f"{len(fresh)} warranty / licence / AMC item(s) need attention", fresh,
                                   intro="These items are expiring soon or have just expired:")
        if tenant_slack.get(tid):
            await send_slack_notification(tenant_slack[tid], f"{len(fresh)} warranty / licence / AMC item(s) need attention", fresh)
        await db.expiry_alerts_sent.insert_many([{"key": k, "tenant_id": tid, "sent_at": datetime.now(timezone.utc).isoformat()} for k in keys])

async def _tenant_summary_lines(tenant_id: Optional[str]) -> list:
    """Plain-text lines for the weekly summary email (also used by 'send me this summary')."""
    tq = {"tenant_id": tenant_id} if tenant_id else {}
    now_iso = datetime.now(timezone.utc).isoformat()
    summary = _summarize_expiring(await _collect_expiring(tenant_id, 30, past_days=0))
    return [
        f"Total assets: {await db.assets.count_documents({**tq, 'is_deleted': {'$ne': True}})}",
        f"Open / In-progress tickets: {await db.tickets.count_documents({**tq, 'status': {'$in': ['open', 'in_progress']}})}",
        f"Tickets past their SLA: {await db.tickets.count_documents({**tq, 'status': {'$in': ['open', 'in_progress']}, 'sla_due_at': {'$lt': now_iso}})}",
        f"Pending orders: {await db.orders.count_documents({**tq, 'status': {'$in': ['pending', 'approved']}})}",
        f"Expiring in 30 days: {summary['warranty']} warranties, {summary['license']} licences, {summary['amc']} AMC contracts",
        f"Over-used licences: {len(await _over_used_licenses(tenant_id))}",
    ]

async def _already_done_today(name: str) -> bool:
    """True if scheduled job `name` already ran today (guards against restarts re-sending)."""
    token = datetime.now(timezone.utc).date().isoformat()
    state = await db.scheduler_state.find_one({"name": name}, {"_id": 0})
    if state and state.get("token") == token:
        return True
    await db.scheduler_state.update_one({"name": name}, {"$set": {"token": token}}, upsert=True)
    return False

async def _backfill_ticket_sla():
    """Give still-open tickets that pre-date SLA tracking a deadline (adds a field only)."""
    async for t in db.tickets.find({"status": {"$in": ["open", "in_progress"]}, "sla_due_at": {"$exists": False}},
                                   {"_id": 0, "id": 1, "created_at": 1, "priority": 1}):
        try:
            await db.tickets.update_one({"id": t["id"]}, {"$set": {"sla_due_at": _sla_due(t["created_at"], str(t.get("priority", "medium")))}})
        except Exception:
            pass

async def _previous_owner_from_history(asset_id: str) -> Optional[str]:
    """Who held this asset before its current holder, read from the assignment history.

    Uses the same fold as the Assignment History tab (_holder_periods), so the column in the
    list and the timeline on the asset page can never disagree. A period still open belongs to
    the current holder; the most recently ended one is the previous owner. An asset that has
    only ever had one holder, or none, has no previous owner."""
    entries = await db.asset_history.find(
        {"asset_id": asset_id, "$or": [{"to_user_id": {"$ne": None}}, {"from_user_id": {"$ne": None}}]},
        {"_id": 0},
    ).sort("date", 1).to_list(500)
    ended = [p for p in _holder_periods(entries) if p.get("to")]
    if not ended:
        return None
    ended.sort(key=lambda p: p["to"] or "")
    return ended[-1]["user_id"]

async def _backfill_previous_owner():
    """Give assets that pre-date the previous_owner field their value, from existing history.

    Adds a field only, and skips assets that already have one, so it is safe on every boot."""
    async for a in db.assets.find({"previous_owner": {"$exists": False}}, {"_id": 0, "id": 1}):
        try:
            await db.assets.update_one(
                {"id": a["id"]},
                {"$set": {"previous_owner": await _previous_owner_from_history(a["id"])}})
        except Exception:
            pass

# ── Scheduled background alerts ─────────────────────────────────────────────
async def run_scheduled_alerts():
    """Background task: runs every 24 hours, sends warranty & maintenance alerts."""
    await asyncio.sleep(30)  # Small delay on startup to let DB connect
    while True:
        try:
            logging.info("Running scheduled alert checks...")
            now = datetime.now(timezone.utc)
            soon_30 = (now + timedelta(days=30)).isoformat()
            soon_7  = (now + timedelta(days=7)).isoformat()
            today   = now.isoformat()

            # Gather all tenant admins grouped by tenant
            admins = await db.users.find(
                {"role": {"$in": ["tenant_admin", "super_admin"]}, "status": "active"},
                {"_id": 0, "id": 1, "email": 1, "name": 1, "tenant_id": 1}
            ).to_list(500)

            tenant_admins: dict = {}
            for a in admins:
                tid = a.get("tenant_id") or "__super__"
                tenant_admins.setdefault(tid, []).append(a)

            # Fetch all active tenants for Slack webhook
            tenants_list = await db.tenants.find({}, {"_id": 0, "id": 1, "settings": 1}).to_list(200)
            tenant_slack: dict = {t["id"]: t.get("settings", {}).get("slack_webhook_url", "") for t in tenants_list}

            # ── Warranty / licence / AMC expiry alerts (once per 60/30/7-day threshold) ──
            await _send_expiry_alerts(tenant_admins, tenant_slack)

            # ── Overdue maintenance alerts ──────────────────────────────────
            # Mark overdue tasks in DB so UI shows correct badge
            await db.maintenance_schedules.update_many(
                {"scheduled_date": {"$lt": today}, "status": {"$in": ["scheduled", "in_progress"]}},
                {"$set": {"status": "overdue"}}
            )
            overdue = await db.maintenance_schedules.find(
                {"scheduled_date": {"$lt": today}, "status": "overdue"},
                {"_id": 0, "asset_id": 1, "title": 1, "scheduled_date": 1, "tenant_id": 1}
            ).to_list(500)

            maint_by_tenant: dict = {}
            for m in overdue:
                tid = m.get("tenant_id") or "__super__"
                maint_by_tenant.setdefault(tid, []).append(
                    f"{m.get('title','?')} — scheduled {m.get('scheduled_date','?')[:10]}"
                )

            for tid, items in maint_by_tenant.items():
                recipients = tenant_admins.get(tid, tenant_admins.get("__super__", []))
                for admin in recipients:
                    await send_alert_email(
                        admin["email"],
                        f"🔧 {len(items)} Overdue Maintenance Task(s)",
                        items,
                        intro="The following maintenance tasks are overdue:"
                    )
                webhook = tenant_slack.get(tid, "")
                if webhook:
                    await send_slack_notification(webhook, f"🔧 {len(items)} overdue maintenance tasks", items)

            # ── Weekly summary report (every Monday) ───────────────────────
            if now.weekday() == 0 and not await _already_done_today("weekly_summary"):  # Monday
                all_tenants = await db.tenants.find({"status": {"$ne": "inactive"}}, {"_id": 0, "id": 1, "name": 1}).to_list(500)
                for tenant in all_tenants:
                    tid = tenant["id"]
                    summary_lines = await _tenant_summary_lines(tid)
                    recipients = tenant_admins.get(tid, [])
                    for admin in recipients:
                        await send_alert_email(
                            admin["email"],
                            f"📊 Weekly Asset Management Summary — {tenant.get('name', tid)}",
                            summary_lines,
                            intro=f"Here is your weekly summary for the week ending {now.strftime('%Y-%m-%d')}:"
                        )

            logging.info("Scheduled alert checks complete.")
        except Exception as e:
            logging.error(f"Scheduled alert error: {e}")

        await asyncio.sleep(86400)  # Sleep 24 hours

# ── Helper: live exchange rates with 1-hour cache ───────────────────────────
async def get_exchange_rates() -> dict:
    """Return USD-based exchange rates. Fetches from exchangerate-api.com, falls back to hardcoded values."""
    global _exchange_rates_cache

    fallback = {
        "USD": 1.0,
        "INR": 83.0,
        "AED": 3.67,
        "SAR": 3.75,
        "EUR": 0.92,
        "GBP": 0.79
    }

    now = datetime.now(timezone.utc)
    cached_at = _exchange_rates_cache.get("fetched_at")
    if (_exchange_rates_cache.get("rates") is not None and
            cached_at is not None and
            (now - cached_at).total_seconds() < 3600):
        return _exchange_rates_cache["rates"]

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                "https://api.exchangerate-api.com/v4/latest/USD",
                timeout=5.0
            )
            resp.raise_for_status()
            raw_rates = resp.json().get("rates", {})
        rates = {k: raw_rates.get(k, fallback[k]) for k in fallback}
        _exchange_rates_cache = {"rates": rates, "fetched_at": now}
        logging.info("Exchange rates refreshed from live API")
        return rates
    except Exception as e:
        logging.warning(f"Live exchange rate fetch failed ({e}); using fallback rates")
        return fallback


# ── Simple in-memory rate limiter ────────────────────────────────────────────
_rate_limit_store: dict = {}         # login attempts: {ip: [timestamp, ...]}
_reset_rate_limit_store: dict = {}   # forgot-password attempts: {ip: [timestamp, ...]}
MAX_AUTH_ATTEMPTS = 5
AUTH_WINDOW_SECONDS = 300  # 5 minutes

def get_client_ip(request: Request) -> str:
    """Get the real client IP, handling Railway/proxy X-Forwarded-For headers."""
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client:
        return request.client.host
    return "unknown"

def check_rate_limit(ip: str, store: dict = _rate_limit_store):
    now = datetime.now(timezone.utc).timestamp()
    attempts = store.get(ip, [])
    attempts = [t for t in attempts if now - t < AUTH_WINDOW_SECONDS]
    if len(attempts) >= MAX_AUTH_ATTEMPTS:
        raise HTTPException(status_code=429, detail="Too many attempts. Please wait 5 minutes and try again.")
    attempts.append(now)
    store[ip] = attempts

# ── Audit log helper ──────────────────────────────────────────────────────────
async def write_audit_log(user_id: str, action: str, resource: str, resource_id: str, details: str = "", tenant_id: Optional[str] = None):
    holder = _audit_written.get()
    label = None
    if holder is not None:
        holder["done"] = True
        label = holder.get("label")
        if label and label not in (details or ""):
            base = details or f"{action.replace('_', ' ').title()} {resource.replace('_', ' ')}"
            details = f"{base}: {label}"
    await db.audit_log.insert_one({
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "user_name": await _audit_user_name(user_id),
        "item_name": label,
        "tenant_id": tenant_id,
        "action": action,
        "resource": resource,
        "resource_id": resource_id,
        "details": details,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })


async def _audit_user_name(user_id: Optional[str]) -> Optional[str]:
    """Snapshot of the actor's name, so the log still names them if the account is later removed."""
    if not user_id:
        return None
    u = await db.users.find_one({"id": user_id}, {"_id": 0, "name": 1, "email": 1})
    return (u.get("name") or u.get("email")) if u else None


def _tenant_scope(current_user) -> dict:
    """Extra filter that limits a write to the caller's own tenant (nothing extra for super admin)."""
    return {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}

def _assert_same_tenant(current_user, record_tenant_id):
    """Non-super-admins may only act on records of their own tenant."""
    if current_user.role != UserRole.SUPER_ADMIN and record_tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Access denied")

# ── Generic audit trail: auto-log every successful write so the Activity Feed is complete
_audit_written: contextvars.ContextVar = contextvars.ContextVar("audit_written", default=None)
_UUID_RE = re.compile(r"^[0-9a-fA-F-]{32,36}$")
_AUDIT_SKIP_PREFIXES = ("/api/auth/", "/api/payments/")
_AUDIT_VERBS = {"POST": "create", "PUT": "update", "PATCH": "update", "DELETE": "delete"}
_AUDIT_SUBACTIONS = {"assign", "checkout", "return", "dispatch", "reject", "dispose", "complete",
                     "checker-approve", "approver-approve", "cancel", "approve"}

_AUDIT_COLLECTIONS = {
    "asset": "assets", "product": "products", "order": "orders", "ticket": "tickets", "user": "users",
    "license": "licenses", "vendor": "vendors", "department": "departments", "location": "locations",
    "group": "groups", "master-qr": "master_qrs", "master_qr": "master_qrs", "reservation": "reservations",
    "amc": "amc_contracts", "maintenance": "maintenance_schedules", "tenant": "tenants",
    "custom-field": "custom_fields", "subscription-tier": "subscription_tiers",
}
_AUDIT_LABEL_FIELDS = ("name", "title", "asset_name", "asset_tag", "serial_number", "email")

async def _audit_item_label(resource: str, resource_id: str) -> Optional[str]:
    """Name of the record about to be changed/deleted (captured before it disappears)."""
    coll = _AUDIT_COLLECTIONS.get(resource)
    if not coll or not resource_id:
        return None
    doc = await db[coll].find_one({"id": resource_id})
    if not doc:
        return None
    return next((str(doc[f]) for f in _AUDIT_LABEL_FIELDS if doc.get(f)), None)

def _audit_from_path(method: str, path: str):
    parts = [p for p in path.split("/") if p][1:]  # drop "api"
    if not parts:
        return None
    resource_id = next((p for p in parts if _UUID_RE.match(p)), "")
    words = [p for p in parts if not _UUID_RE.match(p)]
    action = _AUDIT_VERBS.get(method, method.lower())
    if len(words) > 1 and words[-1] in _AUDIT_SUBACTIONS:
        action = words[-1].replace("-", "_")
        words = words[:-1]
    elif len(words) > 1 and words[-1].startswith("bulk"):
        action = words[-1].replace("-", "_")
        words = words[:-1]
    resource = words[0].rstrip("s") if words else "system"
    if resource.endswith("ie"):
        resource = resource[:-2] + "y"
    return action, resource, resource_id

# ── Password complexity check ─────────────────────────────────────────────────
def validate_password_strength(password: str):
    if len(password) < 12:
        raise HTTPException(status_code=400, detail="Password must be at least 12 characters long")
    if not any(c.isupper() for c in password):
        raise HTTPException(status_code=400, detail="Password must contain at least one uppercase letter")
    if not any(c.islower() for c in password):
        raise HTTPException(status_code=400, detail="Password must contain at least one lowercase letter")
    if not any(c.isdigit() for c in password):
        raise HTTPException(status_code=400, detail="Password must contain at least one number")

# Create the main app
# orjson writes JSON several times faster than the standard library. If it is not installed the app still
# works, it just falls back to the standard JSON response.
try:
    import orjson  # noqa: F401
    from fastapi.responses import ORJSONResponse as _DefaultResponse
except ImportError:
    from fastapi.responses import JSONResponse as _DefaultResponse

app = FastAPI(default_response_class=_DefaultResponse)

from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError):
    """Return 422 details as one readable string so the frontend toast never receives an array."""
    parts = []
    for e in exc.errors():
        loc = ".".join(str(x) for x in e.get("loc", [])[1:])
        parts.append(f"{loc}: {e.get('msg', 'invalid')}" if loc else str(e.get("msg", "invalid")))
    return JSONResponse(status_code=422, content={"detail": "; ".join(parts) or "Invalid input"})
api_router = APIRouter(prefix="/api")

# Health check endpoint
@app.get("/health")
async def health_check():
    try:
        await db.command("ping")
        db_status = "connected"
    except Exception:
        db_status = "disconnected"
    return {"status": "ok", "database": db_status}

# Auth endpoints
@api_router.post("/auth/session")
async def create_session_from_oauth(request: Request, response: Response):
    """Exchange session_id from Emergent OAuth for user data and create session"""
    session_id = request.headers.get('X-Session-ID')
    
    if not session_id:
        raise HTTPException(status_code=400, detail="Missing session ID")
    
    # Call Emergent Auth to exchange session_id for user data
    async with httpx.AsyncClient() as client:
        try:
            oauth_response = await client.get(
                "https://demobackend.emergentagent.com/auth/v1/env/oauth/session-data",
                headers={"X-Session-ID": session_id},
                timeout=10.0
            )
            oauth_response.raise_for_status()
            user_data = oauth_response.json()
        except Exception as e:
            raise HTTPException(status_code=401, detail=f"Failed to validate session: {str(e)}")
    
    # Extract user info
    email = user_data.get("email")
    name = user_data.get("name")
    picture = user_data.get("picture", "")
    oauth_session_token = user_data.get("session_token")
    
    if not email or not oauth_session_token:
        raise HTTPException(status_code=400, detail="Invalid user data from OAuth")
    
    # Check if user exists
    existing_user = await db.users.find_one({"email": email}, {"_id": 0})
    
    if existing_user:
        # Update user data if needed
        user_id = existing_user["id"]
        await db.users.update_one(
            {"id": user_id},
            {"$set": {"name": name, "picture": picture}}
        )
    else:
        # Create new user - Auto-signup with tenant creation for new users
        user_id = str(uuid.uuid4())
        
        # Extract domain from email for tenant
        domain = email.split("@")[1]
        company_name = domain.split(".")[0].title()
        
        # Create tenant for new user
        tenant = Tenant(
            name=company_name,
            domain=domain,
            subdomain="",
            company_name=company_name,
            primary_color="#4F46E5",
            secondary_color="#F1F5F9",
            enabled_features=["products", "orders", "assets", "tickets"],
            settings={"currency": "USD"}
        )
        await db.tenants.insert_one(tenant.model_dump())
        
        # Create user as tenant admin
        user = User(
            id=user_id,
            email=email,
            name=name,
            role=UserRole.TENANT_ADMIN,
            tenant_id=tenant.id,
            permissions=[],
            status="active"
        )
        user_doc = user.model_dump()
        user_doc["picture"] = picture
        await db.users.insert_one(user_doc)
    
    # Store session in database
    expires_at = datetime.now(timezone.utc) + timedelta(days=7)
    session_doc = {
        "user_id": user_id,
        "session_token": oauth_session_token,
        "expires_at": expires_at,
        "created_at": datetime.now(timezone.utc)
    }
    await db.user_sessions.insert_one(session_doc)
    
    # Set httpOnly cookie
    response.set_cookie(
        key="session_token",
        value=oauth_session_token,
        httponly=True,
        secure=True,
        samesite="none",
        path="/",
        max_age=7*24*60*60
    )
    
    # Get complete user data
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    
    # Generate a JWT token so AuthContext can use it seamlessly
    jwt_token = create_access_token({"sub": user_id, "email": email, "role": user["role"]})
    
    return {"message": "Session created", "user": user, "token": jwt_token}


# ── Direct Google OAuth endpoint ─────────────────────────────────────────────
class GoogleAuthRequest(BaseModel):
    code: str
    redirect_uri: Optional[str] = None

@api_router.post("/auth/google")
async def google_oauth_callback(request: GoogleAuthRequest):
    """Exchange a Google OAuth authorization code for a JWT session token."""
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise HTTPException(
            status_code=501,
            detail="Google OAuth is not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in environment variables."
        )

    # Use redirect_uri from the request (must match exactly what was used in the
    # authorization request). Fall back to GOOGLE_REDIRECT_URI env var only if
    # the frontend doesn't send one.
    redirect_uri = request.redirect_uri or GOOGLE_REDIRECT_URI
    if not redirect_uri:
        raise HTTPException(status_code=400, detail="No redirect_uri provided.")

    async with httpx.AsyncClient() as client:
        # Step 1: Exchange authorization code for Google tokens
        token_resp = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": request.code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if token_resp.status_code != 200:
            google_error = token_resp.json().get("error_description") or token_resp.json().get("error") or "unknown error"
            logging.error(f"Google token exchange failed: {token_resp.status_code} {google_error}")
            raise HTTPException(status_code=401, detail=f"Google sign-in failed: {google_error}")

        access_token = token_resp.json().get("access_token")

        # Step 2: Retrieve user profile from Google
        userinfo_resp = await client.get(
            "https://www.googleapis.com/oauth2/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if userinfo_resp.status_code != 200:
            raise HTTPException(status_code=401, detail="Failed to retrieve Google user info")

        user_data = userinfo_resp.json()

    email = user_data.get("email")
    name = user_data.get("name", email)
    picture = user_data.get("picture", "")

    if not email:
        raise HTTPException(status_code=400, detail="Google account returned no email address")

    # Check if user already exists; create them if not
    existing_user = await db.users.find_one({"email": email}, {"_id": 0})

    if existing_user:
        user_id = existing_user["id"]
        await db.users.update_one(
            {"id": user_id},
            {"$set": {"name": name, "picture": picture}},
        )
    else:
        user_id = str(uuid.uuid4())
        domain = email.split("@")[1]
        company_name = domain.split(".")[0].title()

        tenant = Tenant(
            name=company_name,
            domain=domain,
            subdomain="",
            company_name=company_name,
            primary_color="#4F46E5",
            secondary_color="#F1F5F9",
            enabled_features=["products", "orders", "assets", "tickets"],
            settings={"currency": "USD"},
        )
        await db.tenants.insert_one(tenant.model_dump())

        new_user = User(
            id=user_id,
            email=email,
            name=name,
            role=UserRole.TENANT_ADMIN,
            tenant_id=tenant.id,
            permissions=[],
            status="active",
        )
        user_doc = new_user.model_dump()
        user_doc["picture"] = picture
        await db.users.insert_one(user_doc)

    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    jwt_token = create_access_token({"sub": user_id, "email": email, "role": user["role"]})

    return {"message": "Authenticated via Google", "user": user, "token": jwt_token}


async def get_current_user_from_session(request: Request):
    """Get current user from session_token cookie or Authorization header"""
    session_token = request.cookies.get("session_token")
    
    # Fallback to Authorization header
    if not session_token:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            session_token = auth_header.replace("Bearer ", "")
    
    if not session_token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    
    # Find session in database
    session = await db.user_sessions.find_one({"session_token": session_token}, {"_id": 0})
    if not session:
        raise HTTPException(status_code=401, detail="Invalid session")
    
    # Check expiry
    expires_at = session["expires_at"]
    if isinstance(expires_at, str):
        expires_at = datetime.fromisoformat(expires_at)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at < datetime.now(timezone.utc):
        await db.user_sessions.delete_one({"session_token": session_token})
        raise HTTPException(status_code=401, detail="Session expired")
    
    # Get user
    user = await db.users.find_one({"id": session["user_id"]}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    return User(**user)

@api_router.get("/auth/me", response_model=User)
async def get_me_oauth(request: Request, current_user: User = Depends(get_current_user_hybrid)):
    """Get current user info - works with both OAuth session and JWT"""
    return current_user

async def _store_email_log(record: dict) -> None:
    tenant_id = record.get("tenant_id")
    if not tenant_id:
        user = await db.users.find_one({"email": record["to"]}, {"_id": 0, "tenant_id": 1})
        tenant_id = (user or {}).get("tenant_id")
    await db.email_log.insert_one({**record, "id": str(uuid.uuid4()), "tenant_id": tenant_id,
                                   "sent_at": datetime.now(timezone.utc).isoformat()})

mailer.set_log_sink(_store_email_log)

@api_router.get("/email-log")
async def get_email_log(limit: int = 100, status: Optional[str] = None, current_user: User = Depends(get_current_user)):
    """Delivery record of every notification email (newest first). Admins see their own tenant."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    query: dict = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    if status in ("sent", "failed"):
        query["status"] = status
    return await db.email_log.find(query, {"_id": 0}).sort("sent_at", -1).to_list(max(1, min(limit, 500)))

@api_router.post("/auth/test-email")
async def test_email(current_user: User = Depends(get_current_user)):
    """Send a test email to the logged-in user to verify ZeptoMail is working. Admin only."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    if not mailer.is_configured():
        raise HTTPException(status_code=400, detail="Email is not configured. Set ZEPTOMAIL_TOKEN (and optionally ZEPTOMAIL_API_URL) in the backend environment.")
    subject, html_body, text_body = email_templates.test_email(current_user.name)
    if not await mailer.send_mail(to=current_user.email, name=current_user.name, subject=subject, html=html_body, text=text_body):
        raise HTTPException(status_code=502, detail="ZeptoMail did not accept the message. Check the backend logs for the HTTP status.")
    return {"message": f"Test email sent to {current_user.email}"}


@api_router.post("/auth/logout")
async def logout_oauth(request: Request, response: Response):
    """Logout and clear session"""
    session_token = request.cookies.get("session_token")
    if session_token:
        await db.user_sessions.delete_one({"session_token": session_token})
    response.delete_cookie("session_token", path="/")
    return {"message": "Logged out successfully"}

@api_router.post("/auth/register")
async def register(user_data: UserCreate, current_user: User = Depends(get_current_user)):
    # Creating accounts needs a signed-in admin. Public sign-up goes through /auth/signup, which makes its own tenant.
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    if current_user.role != UserRole.SUPER_ADMIN:
        if user_data.role == UserRole.SUPER_ADMIN:
            raise HTTPException(status_code=403, detail="Access denied")
        user_data.tenant_id = current_user.tenant_id
    existing = await db.users.find_one({"email": user_data.email}, {"_id": 0})
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")

    if user_data.role != UserRole.SUPER_ADMIN and not user_data.tenant_id:
        raise HTTPException(status_code=400, detail="Tenant is required for this role")

    if user_data.employee_id and user_data.employee_id.strip() and user_data.tenant_id:
        existing_emp_id = await db.users.find_one(
            {"tenant_id": user_data.tenant_id, "employee_id": user_data.employee_id.strip()},
            {"_id": 0, "id": 1},
        )
        if existing_emp_id:
            raise HTTPException(status_code=400, detail="Employee ID already in use")

    if user_data.tenant_id:
        await check_tier_limit(user_data.tenant_id, "users")

    hashed_password = hash_password(user_data.password)
    user_dict = user_data.model_dump()
    user_dict.pop("password")
    user_dict["first_name"] = user_dict["first_name"].strip()
    user_dict["last_name"] = user_dict["last_name"].strip()
    user_dict["employee_id"] = (user_dict.get("employee_id") or "").strip() or None
    user_dict["name"] = f"{user_dict['first_name']} {user_dict['last_name']}".strip()
    user = User(**user_dict)

    doc = user.model_dump()
    doc["password_hash"] = hashed_password
    await db.users.insert_one(doc)
    
    return {"message": "User registered successfully", "user": user}

@api_router.post("/auth/signup")
async def public_signup(
    company_name: str,
    admin_name: str,
    admin_email: EmailStr,
    admin_password: str,
    domain: str,
    subdomain: str = "",
    currency: str = "USD",
    seed_demo_data: bool = False,
):
    # Input length validation
    if not company_name or len(company_name.strip()) < 2 or len(company_name) > 100:
        raise HTTPException(status_code=400, detail="Company name must be between 2 and 100 characters")
    if not admin_name or len(admin_name.strip()) < 2 or len(admin_name) > 100:
        raise HTTPException(status_code=400, detail="Name must be between 2 and 100 characters")
    if not domain or len(domain) > 253 or not re.match(r'^[a-zA-Z0-9][a-zA-Z0-9\-\.]{0,251}[a-zA-Z0-9]$', domain):
        raise HTTPException(status_code=400, detail="Invalid domain format")
    if subdomain and (len(subdomain) > 63 or not re.match(r'^[a-z0-9][a-z0-9\-]{0,61}[a-z0-9]?$', subdomain.lower())):
        raise HTTPException(status_code=400, detail="Subdomain must be lowercase letters, numbers, and hyphens only (max 63 chars)")
    if currency not in ("USD", "EUR", "GBP", "INR", "AED", "SAR", "SGD", "AUD", "CAD"):
        raise HTTPException(status_code=400, detail="Unsupported currency")

    # Password strength
    validate_password_strength(admin_password)

    # Check if email already exists
    existing_user = await db.users.find_one({"email": admin_email}, {"_id": 0})
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Check if subdomain already exists
    if subdomain:
        existing_tenant = await db.tenants.find_one({"subdomain": subdomain}, {"_id": 0})
        if existing_tenant:
            raise HTTPException(status_code=400, detail="Subdomain already taken")
    
    # Create tenant
    tenant = Tenant(
        name=company_name,
        domain=domain,
        subdomain=subdomain.lower(),
        company_name=company_name,
        primary_color="#4F46E5",
        secondary_color="#F1F5F9",
        enabled_features=["products", "orders", "assets", "tickets"],
        settings={"currency": currency}
    )
    await db.tenants.insert_one(tenant.model_dump())
    
    # Create admin user
    hashed_password = hash_password(admin_password)
    admin_user = User(
        email=admin_email,
        name=admin_name,
        role=UserRole.TENANT_ADMIN,
        tenant_id=tenant.id,
        status="active"
    )
    
    admin_doc = admin_user.model_dump()
    admin_doc["password_hash"] = hashed_password
    await db.users.insert_one(admin_doc)
    
    # Seed demo data only if explicitly requested
    if seed_demo_data:
        try:
            await seed_tenant_demo_data(tenant.id, admin_user.id)
        except Exception as e:
            logger.warning(f"Demo data seeding failed for tenant {tenant.id}: {e}")

    return {
        "message": "Signup successful! You can now login.",
        "tenant_id": tenant.id,
        "user_id": admin_user.id
    }

@api_router.post("/auth/login")
async def login(credentials: UserLogin, request: Request, response: Response):
    client_ip = get_client_ip(request)
    check_rate_limit(client_ip)
    user = await db.users.find_one({"email": credentials.email}, {"_id": 0})
    if not user or not verify_password(credentials.password, user.get("password_hash", "")):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if user.get("status") == "inactive":
        raise HTTPException(status_code=403, detail="This account has been deactivated. Contact your administrator.")

    # Clear any stale Google OAuth session cookie so the new JWT takes full control
    old_session = request.cookies.get("session_token")
    if old_session:
        await db.user_sessions.delete_one({"session_token": old_session})
    response.delete_cookie("session_token", path="/")

    user.pop("password_hash", None)
    token = create_access_token({"sub": user["id"], "email": user["email"], "role": user["role"]})
    await write_audit_log(user["id"], "login", "user", user["id"], f"Login from {client_ip}", tenant_id=user.get("tenant_id"))
    return {"token": token, "user": User(**user)}

# ── "Sign in on phone" QR login ──────────────────────────────────────────────
# A signed-in user mints a short-lived, single-use code, shows it as a QR, and a second device
# redeems it for a normal login session. Only the SHA-256 of the code is stored.
QR_LOGIN_TTL_SECONDS = 90
_qr_login_rate_limit_store: dict = {}   # redeem attempts: {ip: [timestamp, ...]}

def _qr_login_hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()

class QRLoginRedeem(BaseModel):
    code: str = Field(..., min_length=20, max_length=200)

@api_router.post("/auth/qr-login/create")
async def create_qr_login(request: Request, current_user: User = Depends(get_current_user)):
    """Mint a one-time code (valid 90 seconds) that signs another device into the caller's own account.
    Super admin only."""
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Access denied")
    code = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    doc_id = str(uuid.uuid4())
    await db.qr_logins.insert_one({
        "id": doc_id,
        "code_hash": _qr_login_hash(code),
        "user_id": current_user.id,
        "used": False,
        "used_at": None,
        "created_at": now,
        "expires_at": now + timedelta(seconds=QR_LOGIN_TTL_SECONDS),
    })
    await write_audit_log(current_user.id, "qr_login_create", "user", current_user.id,
                          f"Phone sign-in QR created from {get_client_ip(request)}", tenant_id=current_user.tenant_id)
    return {"id": doc_id, "code": code, "expires_in": QR_LOGIN_TTL_SECONDS}

@api_router.get("/auth/qr-login/{qr_id}/status")
async def qr_login_status(qr_id: str, current_user: User = Depends(get_current_user)):
    """Lets the signed-in screen show when its QR was used or expired. Only the creator can ask."""
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Access denied")
    doc = await db.qr_logins.find_one({"id": qr_id, "user_id": current_user.id}, {"_id": 0, "used": 1, "expires_at": 1})
    if not doc:
        return {"status": "expired"}
    if doc["used"]:
        return {"status": "used"}
    expires_at = doc["expires_at"].replace(tzinfo=timezone.utc) if doc["expires_at"].tzinfo is None else doc["expires_at"]
    return {"status": "expired" if expires_at <= datetime.now(timezone.utc) else "pending"}

@api_router.post("/auth/qr-login/redeem")
async def redeem_qr_login(body: QRLoginRedeem, request: Request):
    """Exchange a valid, unused code for a login session. Each code works exactly once."""
    client_ip = get_client_ip(request)
    check_rate_limit(client_ip, _qr_login_rate_limit_store)
    now = datetime.now(timezone.utc)
    # Atomic claim: two simultaneous scans can't both succeed
    doc = await db.qr_logins.find_one_and_update(
        {"code_hash": _qr_login_hash(body.code), "used": False, "expires_at": {"$gt": now}},
        {"$set": {"used": True, "used_at": now, "used_ip": client_ip}},
    )
    if not doc:
        raise HTTPException(status_code=400, detail="This QR code is invalid or has expired. Generate a new one.")
    user = await db.users.find_one({"id": doc["user_id"]}, {"_id": 0})
    # Re-check the role now: an account demoted since the code was made must not get a session
    if not user or user.get("role") != UserRole.SUPER_ADMIN.value:
        raise HTTPException(status_code=400, detail="This QR code is invalid or has expired. Generate a new one.")
    user.pop("password_hash", None)
    token = create_access_token({"sub": user["id"], "email": user["email"], "role": user["role"]})
    await write_audit_log(user["id"], "qr_login", "user", user["id"], f"Phone sign-in via QR from {client_ip}", tenant_id=user.get("tenant_id"))
    return {"token": token, "user": User(**user)}

# Password Reset endpoints
class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str

@api_router.post("/auth/forgot-password")
async def forgot_password(request: ForgotPasswordRequest, req: Request):
    check_rate_limit(get_client_ip(req), _reset_rate_limit_store)
    user = await db.users.find_one({"email": request.email}, {"_id": 0})
    if not user:
        # Don't reveal whether email exists
        return {"message": "If an account with this email exists, a password reset link has been sent."}
    
    reset_token = str(uuid.uuid4())
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    
    await db.password_resets.insert_one({
        "token": reset_token,
        "user_id": user["id"],
        "email": request.email,
        "expires_at": expires_at,
        "used": False,
        "created_at": datetime.now(timezone.utc).isoformat()
    })

    mailer.run_in_background(send_reset_email(
        to_email=request.email,
        reset_token=reset_token,
        user_name=user.get("name", "")
    ))
    return {"message": "If an account with this email exists, a password reset link has been sent."}

@api_router.post("/auth/reset-password")
async def reset_password(request: ResetPasswordRequest):
    reset_record = await db.password_resets.find_one(
        {"token": request.token, "used": False}, {"_id": 0}
    )
    if not reset_record:
        raise HTTPException(status_code=400, detail="Invalid or expired reset token")
    
    if datetime.now(timezone.utc).isoformat() > reset_record["expires_at"]:
        raise HTTPException(status_code=400, detail="Reset token has expired")
    
    validate_password_strength(request.new_password)
    
    hashed = hash_password(request.new_password)
    await db.users.update_one({"id": reset_record["user_id"]}, {"$set": {"password_hash": hashed}})
    invalidate_user_cache(reset_record["user_id"])
    await db.password_resets.update_one({"token": request.token}, {"$set": {"used": True}})
    
    return {"message": "Password has been reset successfully"}

# Tenant endpoints
@api_router.post("/tenants", response_model=Tenant)
async def create_tenant(tenant_data: TenantCreate, current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only super admins can create tenants")
    
    tenant = Tenant(**tenant_data.model_dump())
    await db.tenants.insert_one(tenant.model_dump())
    return tenant

@api_router.get("/tenants", response_model=List[Tenant])
async def get_tenants(current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Access denied")
    
    tenants = await db.tenants.find({}, {"_id": 0}).to_list(1000)
    return [Tenant(**t) for t in tenants]

@api_router.get("/tenants/{tenant_id}", response_model=Tenant)
async def get_tenant(tenant_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN and current_user.tenant_id != tenant_id:
        raise HTTPException(status_code=403, detail="Access denied")
    tenant = await db.tenants.find_one({"id": tenant_id}, {"_id": 0})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    return Tenant(**tenant)

@api_router.patch("/tenants/{tenant_id}", response_model=Tenant)
async def update_tenant(tenant_id: str, tenant_update: TenantUpdate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    tenant = await db.tenants.find_one({"id": tenant_id}, {"_id": 0})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    
    if current_user.role == UserRole.TENANT_ADMIN and current_user.tenant_id != tenant_id:
        raise HTTPException(status_code=403, detail="Access denied")
    
    update_data = tenant_update.model_dump(exclude_unset=True)
    if "subdomain" in update_data:
        sd = (update_data["subdomain"] or "").strip().lower()
        if sd and (len(sd) > 63 or not re.match(r'^[a-z0-9][a-z0-9\-]{0,61}[a-z0-9]?$', sd)):
            raise HTTPException(status_code=400, detail="Subdomain must be lowercase letters, numbers, and hyphens only (max 63 chars)")
        if sd and await db.tenants.find_one({"subdomain": sd, "id": {"$ne": tenant_id}}, {"_id": 0, "id": 1}):
            raise HTTPException(status_code=400, detail="Subdomain already taken")
        update_data["subdomain"] = sd
    # Merge settings key by key so it never conflicts with settings.slack_webhook_url (and keeps other keys)
    _settings_in = update_data.pop("settings", None)
    if isinstance(_settings_in, dict):
        for _k, _v in _settings_in.items():
            update_data[f"settings.{_k}"] = _v
    # Handle slack_webhook_url → store in settings dict
    if "slack_webhook_url" in update_data:
        slack_url = update_data.pop("slack_webhook_url")
        if slack_url is not None:
            update_data["settings.slack_webhook_url"] = slack_url
    await db.tenants.update_one({"id": tenant_id}, {"$set": update_data})
    
    updated_tenant = await db.tenants.find_one({"id": tenant_id}, {"_id": 0})
    return Tenant(**updated_tenant)

@api_router.delete("/tenants/{tenant_id}")
async def delete_tenant(tenant_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only super admins can delete tenants")

    tenant = await db.tenants.find_one({"id": tenant_id}, {"_id": 0})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    # Cascade delete all data belonging to this tenant
    # Collections without a tenant_id of their own are removed through the ids of the parent records first
    user_ids = [d["id"] async for d in db.users.find({"tenant_id": tenant_id}, {"_id": 0, "id": 1})]
    asset_ids = [d["id"] async for d in db.assets.find({"tenant_id": tenant_id}, {"_id": 0, "id": 1})]
    ticket_ids = [d["id"] async for d in db.tickets.find({"tenant_id": tenant_id}, {"_id": 0, "id": 1})]
    order_ids = [d["id"] async for d in db.orders.find({"tenant_id": tenant_id}, {"_id": 0, "id": 1})]
    if ticket_ids:
        await db.ticket_comments.delete_many({"ticket_id": {"$in": ticket_ids}})
    if asset_ids:
        await db.asset_history.delete_many({"asset_id": {"$in": asset_ids}})
        await db.asset_documents.delete_many({"asset_id": {"$in": asset_ids}})
    if order_ids:
        await db.approval_history.delete_many({"entity_id": {"$in": order_ids}})
    if user_ids:
        await db.password_resets.delete_many({"user_id": {"$in": user_ids}})
        await db.user_sessions.delete_many({"user_id": {"$in": user_ids}})
    for col in ["users", "assets", "tickets", "orders", "products", "departments",
                "groups", "locations", "vendors", "licenses", "reservations",
                "maintenance_schedules", "api_keys", "audit_log", "custom_fields",
                "asset_transfers", "ticket_comments", "master_qrs", "approval_workflows",
                "amc_contracts", "asset_documents", "asset_history", "invite_tokens",
                "canned_replies", "password_resets", "stock_audits", "demo_data_registry",
                "email_log", "expiry_alerts_sent", "invoices", "approval_history"]:
        await db[col].delete_many({"tenant_id": tenant_id})

    await db.tenants.delete_one({"id": tenant_id})
    return {"message": f"Tenant '{tenant['name']}' and all related data deleted"}

@api_router.get("/tenants/subdomain/{subdomain}")
async def get_tenant_by_subdomain(subdomain: str):
    tenant = await db.tenants.find_one({"subdomain": subdomain}, {"_id": 0})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    # Return only branding fields needed for the login page — never expose settings or internal IDs
    return {
        "name": tenant.get("name", ""),
        "company_name": tenant.get("company_name", ""),
        "logo_url": tenant.get("logo_url", ""),
        "primary_color": tenant.get("primary_color", "#4F46E5"),
        "secondary_color": tenant.get("secondary_color", "#F1F5F9"),
        "subdomain": tenant.get("subdomain", ""),
    }

# Product endpoints
# ---------------------------------------------------------------------------
# Product categories: one GLOBAL list shared by all tenants (names only).
# Products themselves stay tenant-scoped. Near-duplicates (Laptop / Laptops /
# "laptop ") share a normalized key and cannot both exist.
# ---------------------------------------------------------------------------
def _category_key(name: str) -> str:
    """Normalize a category name so spelling/plural variants collapse to one key."""
    k = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    if len(k) > 3:
        if k.endswith("ies"):
            k = k[:-3] + "y"
        elif k.endswith(("sses", "xes", "ches", "shes")):
            k = k[:-2]
        elif k.endswith("s") and not k.endswith("ss"):
            k = k[:-1]
    return k

async def _product_entry_currency(user: User, tenant_id: Optional[str]) -> Optional[str]:
    """Currency the product form price is entered/shown in: super admin always uses INR, others their tenant's."""
    if user.role == UserRole.SUPER_ADMIN:
        return "INR"
    if not tenant_id:
        return None
    tenant = await db.tenants.find_one({"id": tenant_id}, {"_id": 0, "settings": 1})
    return tenant.get("settings", {}).get("currency") if tenant else None

class CategoryBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)

async def _get_or_create_category(name: str, user: User) -> str:
    """Return the canonical category name for `name`, creating the category if it is new."""
    clean = " ".join((name or "").split())
    key = _category_key(clean)
    if not clean or not key:
        raise HTTPException(status_code=400, detail="Category name must contain letters or numbers")
    existing = await db.product_categories.find_one({"key": key}, {"_id": 0})
    if existing:
        return existing["name"]
    doc = {"id": str(uuid.uuid4()), "name": clean, "key": key,
           "created_by": user.id, "created_by_tenant": user.tenant_id,
           "created_at": datetime.now(timezone.utc).isoformat()}
    try:
        await db.product_categories.insert_one(dict(doc))
    except Exception:  # unique-key race: another request created it first
        existing = await db.product_categories.find_one({"key": key}, {"_id": 0})
        if existing:
            return existing["name"]
        raise
    return clean

async def _labels_for_key(key: str) -> list:
    """All category spellings stored on products (any tenant, incl. soft-deleted) that normalize to `key`."""
    return list({p.get("category") async for p in db.products.find({}, {"_id": 0, "category": 1})
                 if _category_key(p.get("category")) == key})

async def seed_product_categories():
    """Backfill the global list from categories already used by products (insert-only, never edits products)."""
    counts: dict = {}
    async for p in db.products.find({"is_deleted": {"$ne": True}}, {"_id": 0, "category": 1}):
        raw = " ".join((p.get("category") or "").split())
        key = _category_key(raw)
        if key:
            counts.setdefault(key, {}).setdefault(raw, 0)
            counts[key][raw] += 1
    for key, variants in counts.items():
        if await db.product_categories.find_one({"key": key}, {"_id": 1}):
            continue
        name = sorted(variants.items(), key=lambda kv: (-kv[1], len(kv[0]), kv[0]))[0][0]
        try:
            await db.product_categories.insert_one({
                "id": str(uuid.uuid4()), "name": name, "key": key, "created_by": None,
                "created_by_tenant": None, "created_at": datetime.now(timezone.utc).isoformat()})
        except Exception:
            pass

@api_router.get("/product-categories")
async def list_product_categories(current_user: User = Depends(get_current_user)):
    cats = await db.product_categories.find({}, {"_id": 0, "id": 1, "name": 1, "key": 1}).sort("name", 1).to_list(1000)
    if current_user.role == UserRole.SUPER_ADMIN:
        # Super admin sees how many products (all tenants) sit in each category
        counts: dict = {}
        async for p in db.products.find({"is_deleted": {"$ne": True}}, {"_id": 0, "category": 1}):
            k = _category_key(p.get("category"))
            counts[k] = counts.get(k, 0) + 1
        for c in cats:
            c["product_count"] = counts.get(c["key"], 0)
    return cats

@api_router.post("/product-categories")
async def create_product_category(body: CategoryBody, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    clean = " ".join(body.name.split())
    key = _category_key(clean)
    if not key:
        raise HTTPException(status_code=400, detail="Category name must contain letters or numbers")
    existing = await db.product_categories.find_one({"key": key}, {"_id": 0})
    if existing:
        raise HTTPException(status_code=409, detail=f"Category '{existing['name']}' already exists. Please use it instead.")
    name = await _get_or_create_category(clean, current_user)
    cat = await db.product_categories.find_one({"key": key}, {"_id": 0, "id": 1, "name": 1, "key": 1})
    await write_audit_log(current_user.id, "create", "product_category", cat["id"], name, tenant_id=current_user.tenant_id)
    return cat

@api_router.put("/product-categories/{category_id}")
async def rename_product_category(category_id: str, body: CategoryBody, current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only the super admin can rename categories")
    cat = await db.product_categories.find_one({"id": category_id}, {"_id": 0})
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")
    new_name = " ".join(body.name.split())
    new_key = _category_key(new_name)
    if not new_key:
        raise HTTPException(status_code=400, detail="Category name must contain letters or numbers")
    clash = await db.product_categories.find_one({"key": new_key, "id": {"$ne": category_id}}, {"_id": 0, "name": 1})
    if clash:
        raise HTTPException(status_code=409, detail=f"Category '{clash['name']}' already exists.")
    # Only the label changes; every product in this category (all tenants) is relabelled, none removed.
    old_labels = await _labels_for_key(cat["key"])
    if old_labels:
        await db.products.update_many({"category": {"$in": list(old_labels)}}, {"$set": {"category": new_name}})
    await db.product_categories.update_one({"id": category_id}, {"$set": {"name": new_name, "key": new_key}})
    await write_audit_log(current_user.id, "update", "product_category", category_id,
                          f"{cat['name']} -> {new_name}", tenant_id=current_user.tenant_id)
    return {"id": category_id, "name": new_name, "key": new_key}

@api_router.delete("/product-categories/{category_id}")
async def delete_product_category(category_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only the super admin can delete categories")
    cat = await db.product_categories.find_one({"id": category_id}, {"_id": 0})
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")
    async for p in db.products.find({"is_deleted": {"$ne": True}}, {"_id": 0, "category": 1}):
        if _category_key(p.get("category")) == cat["key"]:
            raise HTTPException(status_code=409, detail="This category still has products. Move or delete them first.")
    await db.product_categories.delete_one({"id": category_id})
    await write_audit_log(current_user.id, "delete", "product_category", category_id, cat["name"], tenant_id=current_user.tenant_id)
    return {"message": "Category deleted"}

class MergeBody(BaseModel):
    target_id: str

@api_router.post("/product-categories/{category_id}/merge")
async def merge_product_categories(category_id: str, body: MergeBody, current_user: User = Depends(get_current_user)):
    """Move every product (all tenants) from this category into the target, then remove this category."""
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only the super admin can merge categories")
    if body.target_id == category_id:
        raise HTTPException(status_code=400, detail="Choose a different category to merge into")
    source = await db.product_categories.find_one({"id": category_id}, {"_id": 0})
    target = await db.product_categories.find_one({"id": body.target_id}, {"_id": 0})
    if not source or not target:
        raise HTTPException(status_code=404, detail="Category not found")
    labels = await _labels_for_key(source["key"])
    moved = 0
    if labels:
        res = await db.products.update_many({"category": {"$in": labels}}, {"$set": {"category": target["name"]}})
        moved = res.modified_count
    await db.product_categories.delete_one({"id": category_id})
    await write_audit_log(current_user.id, "update", "product_category", category_id,
                          f"merged '{source['name']}' into '{target['name']}' ({moved} products)", tenant_id=current_user.tenant_id)
    return {"message": f"Merged into {target['name']}", "moved": moved}

# ---------------------------------------------------------------------------
# Deleted products (soft-deleted) can be restored by their own tenant's admins.
# ---------------------------------------------------------------------------
_PRODUCT_ADMIN_ROLES = [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]

@api_router.get("/product-trash")
async def list_deleted_products(current_user: User = Depends(get_current_user)):
    if current_user.role not in _PRODUCT_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Access denied")
    query: dict = {"is_deleted": True}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id
    proj = {"_id": 0, "id": 1, "name": 1, "category": 1, "tenant_id": 1, "price": 1, "stock": 1, "deleted_at": 1}
    return await db.products.find(query, proj).sort("deleted_at", -1).to_list(200)

@api_router.post("/product-trash/{product_id}/restore")
async def restore_deleted_product(product_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role not in _PRODUCT_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Access denied")
    product = await db.products.find_one({"id": product_id, "is_deleted": True}, {"_id": 0})
    if not product or (current_user.role != UserRole.SUPER_ADMIN and product.get("tenant_id") != current_user.tenant_id):
        raise HTTPException(status_code=404, detail="Deleted product not found")
    scope = product.get("tenant_id")
    dup_query: dict = {"name": {"$regex": f"^{re.escape(product['name'])}$", "$options": "i"}, "is_deleted": {"$ne": True}}
    dup_query["$or"] = [{"tenant_id": scope}, {"tenant_id": None}, {"tenant_id": {"$exists": False}}] if scope else [{}]
    dup = await db.products.find_one(dup_query, {"_id": 0, "name": 1})
    if dup:
        raise HTTPException(status_code=409, detail=f"A product named '{dup['name']}' already exists, so this one can't be restored.")
    await db.products.update_one({"id": product_id}, {"$set": {"is_deleted": False}, "$unset": {"deleted_at": ""}})
    if product.get("category"):
        await _get_or_create_category(product["category"], current_user)  # make sure its category chip exists
    await write_audit_log(current_user.id, "restore", "product", product_id, product["name"], tenant_id=current_user.tenant_id)
    return {"message": f"'{product['name']}' restored"}

# ---------------------------------------------------------------------------
# Product backups: snapshots of products + categories (incl. soft-deleted rows).
# Kept in the database (last BACKUP_KEEP); protects against accidental deletes
# and bad edits. Download a snapshot to keep an off-server copy.
# ---------------------------------------------------------------------------
BACKUP_KEEP = 7

async def create_products_backup(reason: str = "scheduled") -> dict:
    snap_id = str(uuid.uuid4())
    products = await db.products.find({}, {"_id": 0}).to_list(None)
    categories = await db.product_categories.find({}, {"_id": 0}).to_list(None)
    items = [{"snapshot_id": snap_id, "kind": "product", "doc": p} for p in products] + \
            [{"snapshot_id": snap_id, "kind": "category", "doc": c} for c in categories]
    for i in range(0, len(items), 500):
        await db.product_backup_items.insert_many(items[i:i + 500])
    meta = {"id": snap_id, "created_at": datetime.now(timezone.utc).isoformat(), "reason": reason,
            "product_count": len(products), "category_count": len(categories)}
    await db.product_backups.insert_one(dict(meta))
    old = await db.product_backups.find({}, {"_id": 0, "id": 1}).sort("created_at", -1).skip(BACKUP_KEEP).to_list(1000)
    for o in old:
        await db.product_backup_items.delete_many({"snapshot_id": o["id"]})
        await db.product_backups.delete_one({"id": o["id"]})
    return meta

async def run_nightly_product_backup():
    """Background task: take a snapshot if the newest one is older than 24 hours."""
    await asyncio.sleep(60)
    while True:
        try:
            latest = await db.product_backups.find_one({}, {"_id": 0, "created_at": 1}, sort=[("created_at", -1)])
            if not latest or datetime.fromisoformat(latest["created_at"]) < datetime.now(timezone.utc) - timedelta(hours=24):
                meta = await create_products_backup("scheduled")
                logger.info("Product backup created: %s products", meta["product_count"])
        except Exception as e:
            logger.error("Product backup failed: %s", e)
        await asyncio.sleep(3600)

def _require_super_admin(user: User):
    if user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only the super admin can manage backups")

@api_router.get("/backups/products")
async def list_product_backups(current_user: User = Depends(get_current_user)):
    _require_super_admin(current_user)
    return await db.product_backups.find({}, {"_id": 0}).sort("created_at", -1).to_list(50)

@api_router.post("/backups/products")
async def create_product_backup_now(current_user: User = Depends(get_current_user)):
    _require_super_admin(current_user)
    meta = await create_products_backup("manual")
    await write_audit_log(current_user.id, "create", "product_backup", meta["id"], f"{meta['product_count']} products", tenant_id=None)
    return meta

@api_router.get("/backups/products/{snapshot_id}/download")
async def download_product_backup(snapshot_id: str, current_user: User = Depends(get_current_user)):
    _require_super_admin(current_user)
    meta = await db.product_backups.find_one({"id": snapshot_id}, {"_id": 0})
    if not meta:
        raise HTTPException(status_code=404, detail="Backup not found")
    items = await db.product_backup_items.find({"snapshot_id": snapshot_id}, {"_id": 0}).to_list(None)
    payload = {"backup": meta,
               "products": [i["doc"] for i in items if i["kind"] == "product"],
               "categories": [i["doc"] for i in items if i["kind"] == "category"]}
    import json as _json
    return Response(content=_json.dumps(payload, default=str), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="products-backup-{meta["created_at"][:10]}.json"'})

@api_router.post("/backups/products/{snapshot_id}/restore-missing")
async def restore_missing_from_backup(snapshot_id: str, current_user: User = Depends(get_current_user)):
    """Re-insert products/categories that no longer exist. Never overwrites or removes anything."""
    _require_super_admin(current_user)
    if not await db.product_backups.find_one({"id": snapshot_id}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Backup not found")
    restored_products = restored_categories = 0
    async for item in db.product_backup_items.find({"snapshot_id": snapshot_id}, {"_id": 0}):
        doc = item["doc"]
        if item["kind"] == "product":
            if not await db.products.find_one({"id": doc["id"]}, {"_id": 1}):
                await db.products.insert_one(dict(doc))
                restored_products += 1
        elif not await db.product_categories.find_one({"key": doc["key"]}, {"_id": 1}):
            try:
                await db.product_categories.insert_one(dict(doc))
                restored_categories += 1
            except Exception:
                pass
    await write_audit_log(current_user.id, "restore", "product_backup", snapshot_id,
                          f"{restored_products} products, {restored_categories} categories", tenant_id=None)
    return {"restored_products": restored_products, "restored_categories": restored_categories}

@api_router.post("/products", response_model=Product)
async def create_product(product_data: ProductCreate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    product_dict = product_data.model_dump()
    # Reuse the existing global category (Laptops -> Laptop) or register a new one
    product_dict["category"] = await _get_or_create_category(product_dict["category"], current_user)
    # Assign tenant_id: super_admin can create global products (no tenant_id) or tenant-specific
    if current_user.role != UserRole.SUPER_ADMIN:
        product_dict["tenant_id"] = current_user.tenant_id
    elif not product_dict.get("tenant_id"):
        product_dict["tenant_id"] = None  # Global product

    # Case-insensitive duplicate check within the same tenant scope
    scope_tenant_id = product_dict.get("tenant_id")
    duplicate_query = {
        "name": {"$regex": f"^{re.escape(product_dict['name'])}$", "$options": "i"},
        "is_deleted": {"$ne": True},
    }
    if scope_tenant_id:
        duplicate_query["$or"] = [{"tenant_id": scope_tenant_id}, {"tenant_id": None}, {"tenant_id": {"$exists": False}}]
    existing = await db.products.find_one(duplicate_query, {"_id": 0, "name": 1})
    if existing:
        raise HTTPException(status_code=409, detail=f"A product named '{existing['name']}' already exists. Please use a different name.")

    # Prices are stored canonically in USD. If the tenant's base currency isn't USD,
    # the price entered in the form is in that currency — convert it to USD for storage.
    tenant_currency = await _product_entry_currency(current_user, scope_tenant_id)
    if tenant_currency and tenant_currency != "USD":
        rate = (await get_exchange_rates()).get(tenant_currency, 1.0)
        product_dict["price_original"] = product_dict["price"]
        product_dict["price_currency"] = tenant_currency
        product_dict["price"] = round(product_dict["price"] / rate, 2)

    product = Product(**product_dict)
    await db.products.insert_one(product.model_dump())
    await write_audit_log(current_user.id, "create", "product", product.id,
                          f"{product.name} ({product.category}) - stock {product.stock}", tenant_id=current_user.tenant_id)
    return product

_PRODUCT_IMAGE_MAGIC = {b"\xff\xd8\xff": "image/jpeg", b"\x89PNG": "image/png", b"GIF8": "image/gif"}
MAX_PRODUCT_IMAGE_BYTES = 2 * 1024 * 1024

def _sniff_image_type(data: bytes) -> Optional[str]:
    for magic, mime in _PRODUCT_IMAGE_MAGIC.items():
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None

@api_router.post("/products/upload-image")
async def upload_product_image(file: UploadFile = File(...), current_user: User = Depends(get_current_user)):
    """Upload a product picture; returns a URL to store in the product's image_url."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    data = await file.read()
    if len(data) > MAX_PRODUCT_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail="Image too large. Maximum size is 2 MB.")
    mime = _sniff_image_type(data)
    if not mime:
        raise HTTPException(status_code=400, detail="Unsupported image. Use JPG, PNG, GIF or WebP.")
    image_id = str(uuid.uuid4())
    await db.product_images.insert_one({
        "id": image_id, "content_type": mime, "data": data,
        "tenant_id": current_user.tenant_id, "uploaded_by": current_user.id,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    return {"image_url": f"/api/products/images/{image_id}"}

@api_router.get("/products/images/{image_id}")
async def get_product_image(image_id: str):
    """Public (unguessable id) so <img> tags can load it without an auth header."""
    doc = await db.product_images.find_one({"id": image_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Image not found")
    return Response(content=bytes(doc["data"]), media_type=doc["content_type"],
                    headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"})

@api_router.put("/products/{product_id}", response_model=Product)
async def update_product(product_id: str, body: ProductUpdate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    product = await db.products.find_one({"id": product_id, "is_deleted": {"$ne": True}}, {"_id": 0})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    # Tenant admins/managers may edit only their own products (global ones belong to super admin)
    if current_user.role != UserRole.SUPER_ADMIN and product.get("tenant_id") != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="You can only edit your organisation's products")

    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(status_code=400, detail="Nothing to update")

    if "category" in changes:
        if _category_key(changes["category"]) == _category_key(product.get("category")):
            changes.pop("category")  # same category, keep the stored label untouched
        else:
            changes["category"] = await _get_or_create_category(changes["category"], current_user)
    if not changes:
        return Product(**product)

    if "name" in changes and changes["name"].lower() != product["name"].lower():
        dup = await db.products.find_one({
            "id": {"$ne": product_id}, "is_deleted": {"$ne": True},
            "name": {"$regex": f"^{re.escape(changes['name'])}$", "$options": "i"},
            "$or": [{"tenant_id": product.get("tenant_id")}, {"tenant_id": None}, {"tenant_id": {"$exists": False}}],
        }, {"_id": 0, "name": 1})
        if dup:
            raise HTTPException(status_code=409, detail=f"A product named '{dup['name']}' already exists.")

    # Prices are stored in USD; the form sends the tenant's currency (same as create)
    if "price" in changes:
        tenant_currency = await _product_entry_currency(current_user, product.get("tenant_id"))
        if tenant_currency and tenant_currency != "USD":
            rate = (await get_exchange_rates()).get(tenant_currency, 1.0)
            changes["price_original"] = changes["price"]
            changes["price_currency"] = tenant_currency
            changes["price"] = round(changes["price"] / rate, 2)

    await db.products.update_one({"id": product_id}, {"$set": changes})
    updated = await db.products.find_one({"id": product_id}, {"_id": 0})
    await write_audit_log(current_user.id, "update", "product", product_id,
                          f"{updated['name']} - changed {', '.join(sorted(changes.keys()))}", tenant_id=current_user.tenant_id)
    return Product(**updated)

@api_router.get("/products")
async def get_products(
    currency: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    search: Optional[str] = Query(None, description="Search by name or category"),
    category: Optional[str] = Query(None, description="Filter by category"),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=500)
):
    base: dict = {"is_deleted": {"$ne": True}}
    # Filter: show tenant's own products + global products (tenant_id is None)
    if current_user.role == UserRole.SUPER_ADMIN:
        query = base
    else:
        query = {**base, "$or": [
            {"tenant_id": current_user.tenant_id},
            {"tenant_id": None},
            {"tenant_id": {"$exists": False}}
        ]}

    if search:
        query["$and"] = [{"$or": [
            {"name": {"$regex": re.escape(search), "$options": "i"}},
            {"category": {"$regex": re.escape(search), "$options": "i"}}
        ]}]
    if category:
        query["category"] = {"$regex": re.escape(category), "$options": "i"}
    
    skip = (page - 1) * limit
    products = await db.products.find(query, {"_id": 0}).sort("created_at", -1).skip(skip).limit(limit).to_list(limit)
    
    # Fetch live exchange rates (cached for 1 hour, falls back to hardcoded values)
    conversion_rates = await get_exchange_rates()

    # Get tenant currency if not specified
    if not currency and current_user.role == UserRole.SUPER_ADMIN:
        currency = "INR"
    elif not currency and current_user.tenant_id:
        tenant = await db.tenants.find_one({"id": current_user.tenant_id}, {"_id": 0})
        if tenant and tenant.get("settings", {}).get("currency"):
            currency = tenant["settings"]["currency"]

    for product in products:
        product["category_key"] = _category_key(product.get("category"))

    # Apply currency conversion
    if currency and currency != "USD":
        rate = conversion_rates.get(currency, 1.0)
        for product in products:
            if product.get("price_original") is not None and product.get("price_currency") == currency:
                product["price"] = product["price_original"]  # exact entered value, no conversion
            else:
                product["price"] = round(product["price"] * rate, 2)
            product["display_currency"] = currency
    else:
        for product in products:
            product["display_currency"] = "USD"
    
    return products

@api_router.get("/products/{product_id}", response_model=Product)
async def get_product(product_id: str, current_user: User = Depends(get_current_user)):
    product = await db.products.find_one({"id": product_id, "is_deleted": {"$ne": True}}, {"_id": 0})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    if product.get("tenant_id") and current_user.role != UserRole.SUPER_ADMIN and product["tenant_id"] != current_user.tenant_id:
        raise HTTPException(status_code=404, detail="Product not found")
    return Product(**product)

@api_router.post("/products/bulk-import")
async def bulk_import_products(file: UploadFile = File(...), current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    filename = file.filename.lower()
    if not (filename.endswith('.csv') or filename.endswith('.xlsx') or filename.endswith('.xls')):
        raise HTTPException(status_code=400, detail="Unsupported file format. Please upload a CSV or Excel (.xlsx) file.")
    
    content = await file.read()
    MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="File too large. Maximum allowed size is 10 MB.")

    try:
        import io
        import csv as csv_module
        
        rows = []
        
        if filename.endswith('.csv'):
            text = content.decode('utf-8-sig')
            reader = csv_module.DictReader(io.StringIO(text))
            for row in reader:
                rows.append(row)
        else:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True)
            ws = wb.active
            headers = [cell.value for cell in next(ws.iter_rows(min_row=1, max_row=1))]
            headers = [h.strip().lower().replace(' ', '_') if h else '' for h in headers]
            for row in ws.iter_rows(min_row=2, values_only=True):
                row_dict = {}
                for i, val in enumerate(row):
                    if i < len(headers) and headers[i]:
                        row_dict[headers[i]] = val
                if any(row_dict.values()):
                    rows.append(row_dict)
            wb.close()
        
        if not rows:
            raise HTTPException(status_code=400, detail="File is empty or has no data rows")
        
        # Map and validate products
        imported = 0
        errors = []
        
        for idx, row in enumerate(rows, start=2):
            name = str(row.get('name', '') or '').strip()
            category = str(row.get('category', '') or '').strip()
            description = str(row.get('description', '') or '').strip()
            
            if not name:
                errors.append(f"Row {idx}: Missing product name")
                continue
            if not category:
                errors.append(f"Row {idx}: Missing category")
                continue
            
            try:
                price = float(row.get('price', 0) or 0)
            except (ValueError, TypeError):
                errors.append(f"Row {idx}: Invalid price")
                continue
            
            if price < 0:
                price = 0.0
            
            try:
                stock = int(float(row.get('stock', 0) or 0))
            except (ValueError, TypeError):
                stock = 0
            
            product = Product(
                name=name,
                category=await _get_or_create_category(category, current_user),
                description=description or name,
                price=price,
                stock=max(0, stock),
                image_url=str(row.get('image_url', '') or '').strip(),
                tenant_id=current_user.tenant_id if current_user.role != UserRole.SUPER_ADMIN else None
            )
            await db.products.insert_one(product.model_dump())
            imported += 1
        
        result = {"imported": imported, "total_rows": len(rows), "errors": errors[:20]}
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to parse file: {str(e)}")

# Order endpoints
@api_router.post("/orders", response_model=Order)
async def create_order(order_data: OrderCreate, current_user: User = Depends(get_current_user)):
    await check_tier_limit(current_user.tenant_id, "orders")
    if order_data.quantity < 1:
        raise HTTPException(status_code=400, detail="Quantity must be at least 1")
    prod = await db.products.find_one({"id": order_data.product_id, "is_deleted": {"$ne": True}}, {"_id": 0, "stock": 1, "tenant_id": 1})
    if not prod or (current_user.role != UserRole.SUPER_ADMIN and prod.get("tenant_id") not in (None, "", current_user.tenant_id)):
        raise HTTPException(status_code=404, detail="Product not found")
    if order_data.quantity > prod.get("stock", 0):
        raise HTTPException(status_code=400, detail=f"Only {prod.get('stock', 0)} in stock")
    order = Order(
        **order_data.model_dump(),
        tenant_id=current_user.tenant_id or "default",
        user_id=current_user.id
    )
    await db.orders.insert_one(order.model_dump())

    mailer.run_in_background(notifications.notify_order_event(db, order.id, "submitted"))

    # Notify admins/managers about new order awaiting approval
    product = await db.products.find_one({"id": order_data.product_id}, {"_id": 0, "name": 1})
    product_name = product["name"] if product else "Unknown Product"
    admin_query = {"role": {"$in": ["tenant_admin", "asset_manager"]}, "tenant_id": current_user.tenant_id}
    admins = await db.users.find(admin_query, {"_id": 0, "email": 1}).to_list(50)
    for admin in admins:
        if admin.get("email"):
            await send_alert_email(
                admin["email"],
                "📦 New Order Awaiting Your Approval",
                [f"{current_user.name} ordered {order_data.quantity}x {product_name}"],
                "A new order has been submitted and is waiting for approval:"
            )
    return order

@api_router.get("/orders", response_model=List[Order])
async def get_orders(
    current_user: User = Depends(get_current_user),
    status: Optional[str] = Query(None, description="Filter by status"),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=500)
):
    query: dict = {}
    if current_user.role == UserRole.EMPLOYEE:
        query["user_id"] = current_user.id
    elif current_user.role in [UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]:
        query["tenant_id"] = current_user.tenant_id

    if status:
        query["status"] = status

    skip = (page - 1) * limit
    orders = await db.orders.find(query, {"_id": 0}).skip(skip).limit(limit).to_list(limit)
    return [Order(**o) for o in orders]

@api_router.patch("/orders/{order_id}", response_model=Order)
async def update_order(order_id: str, order_update: OrderUpdate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    _assert_same_tenant(current_user, order.get("tenant_id"))
    if order.get("status") != OrderStatus.PENDING:
        raise HTTPException(status_code=400, detail=f"Order is already {order.get('status')} and can no longer be changed this way")
    if order_update.status == OrderStatus.APPROVED:
        workflow = await db.approval_workflows.find_one({"tenant_id": order.get("tenant_id"), "entity_type": "order"}, {"_id": 0})
        if workflow and workflow.get("requires_checker") and order.get("approval_stage") != ApprovalStage.CHECKER:
            raise HTTPException(status_code=400, detail="Checker approval required before final approval")

    update_data = order_update.model_dump(exclude_unset=True)
    if order_update.status in [OrderStatus.APPROVED, OrderStatus.REJECTED]:
        update_data["approved_by"] = current_user.id
        update_data["approval_date"] = datetime.now(timezone.utc).isoformat()

    # Atomically deduct stock before marking approved — prevents race condition
    if order_update.status == OrderStatus.APPROVED:
        qty = order.get("quantity", 1)
        stock_result = await db.products.find_one_and_update(
            {"id": order["product_id"], "stock": {"$gte": qty}},
            {"$inc": {"stock": -qty}},
            return_document=True
        )
        if stock_result is None:
            raise HTTPException(status_code=409, detail="Insufficient stock — order cannot be approved")

    await db.orders.update_one({"id": order_id}, {"$set": update_data})

    # Notify order creator of approval/rejection
    if order_update.status in [OrderStatus.APPROVED, OrderStatus.REJECTED]:
        creator = await db.users.find_one({"id": order.get("user_id")}, {"_id": 0, "email": 1, "name": 1})
        if creator and creator.get("email"):
            product = await db.products.find_one({"id": order["product_id"]}, {"_id": 0, "name": 1})
            product_name = product["name"] if product else "your item"
            status_word = "approved ✅" if order_update.status == OrderStatus.APPROVED else "rejected ❌"
            await send_alert_email(
                creator["email"],
                f"Order {status_word.upper()} — {product_name}",
                [f"Your order for {order.get('quantity', 1)}x {product_name} has been {status_word} by {current_user.name}."],
                "Here is an update on your order:"
            )

    updated_order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    return Order(**updated_order)

# Asset endpoints
@api_router.post("/assets", response_model=Asset)
async def create_asset(asset_data: AssetCreate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")

    # Prevent tenant admins/managers from creating assets for other tenants
    if current_user.role != UserRole.SUPER_ADMIN and asset_data.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Cannot create assets for other tenants")

    await check_tier_limit(asset_data.tenant_id, "assets")
    asset = Asset(**asset_data.model_dump())
    await db.assets.insert_one(asset.model_dump())
    
    history = AssetHistory(
        asset_id=asset.id,
        action="created",
        performed_by=current_user.id,
        notes="Asset created"
    )
    await db.asset_history.insert_one(history.model_dump())
    
    return asset

class BulkAssetItem(BaseModel):
    serial_number: str = Field(..., min_length=1, max_length=100)
    asset_tag: Optional[str] = Field(None, max_length=100)

class BulkAssetCreate(BaseModel):
    product_id: str
    location: str = Field(..., min_length=1, max_length=200)
    purchase_date: Optional[str] = None
    purchase_price: float = 0.0
    warranty_end_date: Optional[str] = None
    items: List[BulkAssetItem] = Field(..., min_length=1, max_length=500)

@api_router.post("/assets/bulk-create")
async def bulk_create_assets(data: BulkAssetCreate, current_user: User = Depends(get_current_user)):
    """Create many assets at once from scanned serial numbers (shared product/location/date).
    Blank asset tags are auto-generated as AST-00001, AST-00002, ... Duplicates are skipped, not fatal."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    tenant_id = current_user.tenant_id or "default"

    product = await db.products.find_one({"id": data.product_id, "is_deleted": {"$ne": True}}, {"_id": 0, "tenant_id": 1})
    if not product or (current_user.role != UserRole.SUPER_ADMIN and product.get("tenant_id") not in (None, "", tenant_id)):
        raise HTTPException(status_code=400, detail="Product not found")

    # Next auto tag number for this tenant
    next_num = 1
    async for a in db.assets.find({"tenant_id": tenant_id, "asset_tag": {"$regex": r"^AST-\d+$"}}, {"_id": 0, "asset_tag": 1}):
        next_num = max(next_num, int(a["asset_tag"][4:]) + 1)

    created, skipped = [], []
    seen_serials = set()
    for item in data.items:
        serial = item.serial_number.strip()
        key = serial.lower()
        if not serial:
            continue
        if key in seen_serials:
            skipped.append({"serial_number": serial, "reason": "Duplicate in this batch"})
            continue
        seen_serials.add(key)

        exists = await db.assets.find_one(
            {"tenant_id": tenant_id, "is_deleted": {"$ne": True},
             "serial_number": {"$regex": f"^{re.escape(serial)}$", "$options": "i"}},
            {"_id": 0, "asset_tag": 1},
        )
        if exists:
            skipped.append({"serial_number": serial, "reason": f"Already exists as {exists.get('asset_tag', '')}"})
            continue

        tag = (item.asset_tag or "").strip()
        if not tag:
            tag = f"AST-{next_num:05d}"
            next_num += 1

        try:
            await check_tier_limit(tenant_id, "assets")
        except HTTPException as e:
            skipped.append({"serial_number": serial, "reason": e.detail})
            continue

        asset = Asset(
            asset_tag=tag, product_id=data.product_id, serial_number=serial, tenant_id=tenant_id,
            location=data.location, purchase_date=data.purchase_date,
            purchase_price=data.purchase_price, warranty_end_date=data.warranty_end_date,
        )
        await db.assets.insert_one(asset.model_dump())
        await db.asset_history.insert_one(AssetHistory(
            asset_id=asset.id, action="created", performed_by=current_user.id, notes="Asset created via scan"
        ).model_dump())
        created.append({"id": asset.id, "asset_tag": tag, "serial_number": serial})

    return {"created": created, "skipped": skipped}

@api_router.get("/assets", response_model=List[Asset])
async def get_assets(
    current_user: User = Depends(get_current_user),
    status: Optional[str] = Query(None, description="Filter by status"),
    search: Optional[str] = Query(None, description="Search by name or serial number"),
    is_demo: Optional[bool] = Query(None, description="Filter demo assets"),
    department_id: Optional[str] = Query(None, description="Filter by department"),
    product_id: Optional[str] = Query(None, description="Filter by product"),
    category: Optional[str] = Query(None, description="Filter by product category"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(50, ge=1, le=500, description="Results per page")
):
    query: dict = {"is_deleted": {"$ne": True}}
    if category:
        ckey = _category_key(category)
        cat_product_ids = [p["id"] async for p in db.products.find({}, {"_id": 0, "id": 1, "category": 1})
                           if _category_key(p.get("category")) == ckey]
        query["product_id"] = {"$in": cat_product_ids}
    if current_user.role == UserRole.EMPLOYEE:
        # Employees can see available assets (for reservations) or their own assigned assets
        if status == "available":
            query["tenant_id"] = current_user.tenant_id
        else:
            query["assigned_to"] = current_user.id
    elif current_user.role in [UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]:
        query["tenant_id"] = current_user.tenant_id

    if status:
        query["status"] = status
    if is_demo is not None:
        query["is_demo"] = is_demo
    if department_id:
        query["department_id"] = department_id
    if product_id:
        # an explicit product narrows the category filter instead of replacing it
        if category and product_id not in query["product_id"]["$in"]:
            query["product_id"] = {"$in": []}
        else:
            query["product_id"] = product_id
    if search:
        query["$or"] = [
            {"name": {"$regex": re.escape(search), "$options": "i"}},
            {"serial_number": {"$regex": re.escape(search), "$options": "i"}},
            {"asset_tag": {"$regex": re.escape(search), "$options": "i"}}
        ]

    skip = (page - 1) * limit
    assets = await db.assets.find(query, {"_id": 0, "photo_url": 0}).skip(skip).limit(limit).to_list(limit)
    return [Asset(**a) for a in assets]

@api_router.patch("/assets/{asset_id}/assign", response_model=Asset)
async def assign_asset(asset_id: str, assignment: AssetAssign, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    asset = await db.assets.find_one({"id": asset_id}, {"_id": 0})
    if not asset or (current_user.role != UserRole.SUPER_ADMIN and asset.get("tenant_id") != current_user.tenant_id):
        raise HTTPException(status_code=404, detail="Asset not found")
    recipient = await db.users.find_one({"id": assignment.assigned_to}, {"_id": 0, "tenant_id": 1})
    if not recipient or recipient.get("tenant_id") != asset.get("tenant_id"):
        raise HTTPException(status_code=404, detail="User not found")
    
    previous_holder = await _holder_of(asset)
    update_data = {
        "assigned_to": assignment.assigned_to,
        "assigned_date": datetime.now(timezone.utc).isoformat(),
        "status": AssetStatus.ASSIGNED
    }
    # Reassigning records who it came from; assigning a free asset leaves the old value alone,
    # so the last real holder survives a trip through the store.
    if previous_holder and previous_holder != assignment.assigned_to:
        update_data["previous_owner"] = previous_holder

    await db.assets.update_one({"id": asset_id}, {"$set": update_data})

    names = await _user_names([previous_holder, assignment.assigned_to])
    to_name = names.get(assignment.assigned_to, assignment.assigned_to)
    notes = f"Assigned to {to_name}"
    if previous_holder:
        notes = f"Reassigned from {names.get(previous_holder, previous_holder)} to {to_name}"
    await _record_history(asset_id, "assigned", current_user.id, notes,
                          from_user_id=previous_holder, to_user_id=assignment.assigned_to)

    mailer.run_in_background(notifications.notify_asset_assigned(db, asset_id, assignment.assigned_to, current_user.name))

    updated_asset = await db.assets.find_one({"id": asset_id}, {"_id": 0})
    return Asset(**updated_asset)

@api_router.patch("/assets/{asset_id}", response_model=Asset)
async def update_asset(asset_id: str, asset_update: AssetUpdate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    asset = await db.assets.find_one({"id": asset_id}, {"_id": 0})
    if not asset or (current_user.role != UserRole.SUPER_ADMIN and asset.get("tenant_id") != current_user.tenant_id):
        raise HTTPException(status_code=404, detail="Asset not found")
    
    update_data = asset_update.model_dump(exclude_unset=True)
    if update_data.get("department_id"):
        await _assert_department_in_tenant(update_data["department_id"], asset.get("tenant_id"))
    ops: dict = {"$set": update_data}
    # Back in the store (or disposed): the old holder must not stay attached to the asset,
    # but it is remembered as the previous owner so the trail is not lost.
    if asset_update.status in (AssetStatus.AVAILABLE, AssetStatus.DISPOSED):
        ops["$unset"] = {"assigned_to": "", "checked_out_to": ""}
        departing_holder = await _holder_of(asset)
        if departing_holder:
            update_data["previous_owner"] = departing_holder
    await db.assets.update_one({"id": asset_id}, ops)

    action = "updated"
    from_user_id = None
    if asset_update.status == AssetStatus.DISPOSED:
        action = "disposed"
    elif asset_update.status == AssetStatus.AVAILABLE and asset.get("status") != AssetStatus.AVAILABLE.value:
        # Only a real change to "available" is a retrieval; re-saving an available asset is a plain edit
        action = "retrieved"
        from_user_id = await _holder_of(asset)

    # previous_owner is a bookkeeping id, not an edit: the timeline shows the move itself
    await _record_history(
        asset_id, action, current_user.id,
        "; ".join(
            f"{k.replace('_', ' ').title()} set to {getattr(v, 'value', v)}"
            for k, v in update_data.items() if k != "previous_owner"
        ) or "No changes",
        from_user_id=from_user_id,
    )

    if action == "retrieved" and from_user_id:
        mailer.run_in_background(notifications.notify_asset_returned(db, asset_id, from_user_id, retrieved=True))

    updated_asset = await db.assets.find_one({"id": asset_id}, {"_id": 0})
    return Asset(**updated_asset)

# Ticket endpoints
@api_router.post("/tickets", response_model=Ticket)
async def create_ticket(ticket_data: TicketCreate, current_user: User = Depends(get_current_user)):
    await check_tier_limit(current_user.tenant_id, "tickets")
    ticket_number = await _next_ticket_number(current_user.tenant_id or "default")
    
    tenant_id = current_user.tenant_id or "default"
    fields = ticket_data.model_dump()
    asset_tag = ""
    if fields.get("asset_id"):
        asset = await db.assets.find_one({"id": fields["asset_id"], "is_deleted": {"$ne": True}}, {"_id": 0, "tenant_id": 1, "asset_tag": 1})
        if not asset or (current_user.role != UserRole.SUPER_ADMIN and asset.get("tenant_id") != current_user.tenant_id):
            raise HTTPException(status_code=404, detail="Asset not found")
        asset_tag = asset.get("asset_tag", "")

    ticket = Ticket(
        **fields,
        asset_tag=asset_tag,
        ticket_number=ticket_number,
        tenant_id=tenant_id,
        created_by=current_user.id,
        assigned_to=await _pick_helpdesk_agent(tenant_id),
    )
    ticket.sla_due_at = _sla_due(ticket.created_at, ticket.priority.value)
    await db.tickets.insert_one(ticket.model_dump())
    mailer.run_in_background(notifications.notify_ticket_event(db, ticket.id, ["created"]))
    return ticket

@api_router.get("/tickets", response_model=List[Ticket])
async def get_tickets(
    current_user: User = Depends(get_current_user),
    status: Optional[str] = Query(None, description="Filter by status"),
    priority: Optional[str] = Query(None, description="Filter by priority"),
    search: Optional[str] = Query(None, description="Search by title"),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=500)
):
    query: dict = {}
    if current_user.role == UserRole.EMPLOYEE:
        query["created_by"] = current_user.id
    elif current_user.role in [UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]:
        query["tenant_id"] = current_user.tenant_id

    if status:
        query["status"] = status
    if priority:
        query["priority"] = priority
    if search:
        query["title"] = {"$regex": re.escape(search), "$options": "i"}

    skip = (page - 1) * limit
    tickets = await db.tickets.find(query, {"_id": 0}).skip(skip).limit(limit).to_list(limit)
    return [Ticket(**t) for t in tickets]

@api_router.patch("/tickets/{ticket_id}", response_model=Ticket)
async def update_ticket(ticket_id: str, ticket_update: TicketUpdate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    ticket = await db.tickets.find_one({"id": ticket_id}, {"_id": 0})
    if not ticket or (current_user.role != UserRole.SUPER_ADMIN and ticket.get("tenant_id") != current_user.tenant_id):
        raise HTTPException(status_code=404, detail="Ticket not found")

    update_data = ticket_update.model_dump(exclude_unset=True)
    if update_data.get("assigned_to"):
        await _assert_user_in_tenant(update_data["assigned_to"], ticket.get("tenant_id"), "Assignee")
    now_iso = datetime.now(timezone.utc).isoformat()
    update_data["updated_at"] = now_iso
    unset: dict = {}
    if "priority" in update_data:
        update_data["sla_due_at"] = _sla_due(ticket["created_at"], update_data["priority"].value)
    if "status" in update_data:
        if update_data["status"] in (TicketStatus.RESOLVED, TicketStatus.CLOSED):
            update_data["resolved_at"] = ticket.get("resolved_at") or now_iso
        else:
            unset["resolved_at"] = ""

    ops: dict = {"$set": update_data}
    if unset:
        ops["$unset"] = unset
    await db.tickets.update_one({"id": ticket_id}, ops)
    events = []
    if "status" in update_data and update_data["status"] != ticket.get("status"):
        events.append("status")
    if "assigned_to" in update_data and update_data["assigned_to"] and update_data["assigned_to"] != ticket.get("assigned_to"):
        events.append("assigned")
    if events:
        mailer.run_in_background(notifications.notify_ticket_event(db, ticket_id, events))
    updated_ticket = await db.tickets.find_one({"id": ticket_id}, {"_id": 0})
    return Ticket(**updated_ticket)

# -- Helpdesk helpers: SLA, auto-assign, canned replies -----------------------
SLA_HOURS = {"critical": 4, "high": 8, "medium": 24, "low": 72}

def _sla_due(created_iso: str, priority: str) -> str:
    """Deadline for a ticket, from its creation time and priority."""
    created = datetime.fromisoformat(created_iso)
    return (created + timedelta(hours=SLA_HOURS.get(priority, 24))).isoformat()

async def _pick_helpdesk_agent(tenant_id: str) -> Optional[str]:
    """Least-loaded active helpdesk agent of the tenant (open + in-progress tickets); None if there is none."""
    agents = await db.users.find({"tenant_id": tenant_id, "role": "helpdesk_agent", "status": {"$ne": "inactive"}},
                                 {"_id": 0, "id": 1}).to_list(200)
    if not agents:
        return None
    loads = []
    for a in agents:
        n = await db.tickets.count_documents({"tenant_id": tenant_id, "assigned_to": a["id"], "status": {"$in": ["open", "in_progress"]}})
        loads.append((n, a["id"]))
    return min(loads)[1]

DEFAULT_CANNED_REPLIES = [
    ("Acknowledged", "Hi, thanks for reaching out. We have received your request and are looking into it."),
    ("Need more details", "Could you share more details (what you were doing, any error message, and a screenshot if possible) so we can investigate?"),
    ("Restart and retry", "Please restart your device and try again. If the issue continues, reply here and we will take a closer look."),
    ("Replacement arranged", "We are arranging a replacement for the affected device. We will update you with the pickup/delivery details shortly."),
    ("Resolved", "This issue has been resolved. Please reply if you face it again and we will reopen the ticket."),
]

class CannedReplyBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=100)
    content: str = Field(..., min_length=1, max_length=2000)

_HELPDESK_ROLES = [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]

@api_router.get("/canned-replies")
async def list_canned_replies(current_user: User = Depends(get_current_user)):
    if current_user.role not in _HELPDESK_ROLES:
        raise HTTPException(status_code=403, detail="Access denied")
    tid = current_user.tenant_id or "default"
    replies = await db.canned_replies.find({"tenant_id": tid}, {"_id": 0, "seeded": 0}).sort("title", 1).to_list(200)
    if not replies and not await db.canned_replies.find_one({"tenant_id": tid, "seeded": True}, {"_id": 1}):
        # First visit: give the tenant a starter set (they can delete or add their own)
        docs = [{"id": str(uuid.uuid4()), "tenant_id": tid, "title": t, "content": c, "seeded": True} for t, c in DEFAULT_CANNED_REPLIES]
        await db.canned_replies.insert_many([dict(d) for d in docs])
        replies = sorted(({k: v for k, v in d.items() if k != "seeded"} for d in docs), key=lambda r: r["title"])
    return replies

@api_router.post("/canned-replies")
async def create_canned_reply(body: CannedReplyBody, current_user: User = Depends(get_current_user)):
    if current_user.role not in _HELPDESK_ROLES:
        raise HTTPException(status_code=403, detail="Access denied")
    doc = {"id": str(uuid.uuid4()), "tenant_id": current_user.tenant_id or "default", "title": body.title.strip(), "content": body.content.strip()}
    await db.canned_replies.insert_one(dict(doc))
    return doc

@api_router.delete("/canned-replies/{reply_id}")
async def delete_canned_reply(reply_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role not in _HELPDESK_ROLES:
        raise HTTPException(status_code=403, detail="Access denied")
    res = await db.canned_replies.delete_one({"id": reply_id, "tenant_id": current_user.tenant_id or "default"})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Reply not found")
    return {"message": "Reply deleted"}

# Dashboard stats
@api_router.get("/dashboard/stats")
async def get_dashboard_stats(current_user: User = Depends(get_current_user)):
    query = {}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id

    # Independent counts run side by side: the call takes as long as the slowest one, not the sum of all of them.
    
    ticket_query = query.copy()
    if current_user.role == UserRole.EMPLOYEE:
        ticket_query["created_by"] = current_user.id
    
    total_assets, assigned_assets, available_assets, maintenance_assets, open_tickets, pending_orders = await asyncio.gather(
        db.assets.count_documents({**query, "is_deleted": {"$ne": True}}),
        db.assets.count_documents({**query, "is_deleted": {"$ne": True}, "status": AssetStatus.ASSIGNED}),
        db.assets.count_documents({**query, "is_deleted": {"$ne": True}, "status": AssetStatus.AVAILABLE}),
        db.assets.count_documents({**query, "is_deleted": {"$ne": True}, "status": AssetStatus.UNDER_MAINTENANCE}),
        db.tickets.count_documents({**ticket_query, "status": TicketStatus.OPEN}),
        db.orders.count_documents({**query, "status": OrderStatus.PENDING}),
    )
    
    stats = {
        "total_assets": total_assets,
        "assigned_assets": assigned_assets,
        "available_assets": available_assets,
        "maintenance_assets": maintenance_assets,
        "other_assets": max(0, total_assets - assigned_assets - available_assets - maintenance_assets),
        "open_tickets": open_tickets,
        "pending_orders": pending_orders
    }
    
    if current_user.role == UserRole.SUPER_ADMIN:
        stats["total_tenants"], stats["total_users"] = await asyncio.gather(
            db.tenants.count_documents({}), db.users.count_documents({}))
    
    return stats

# Users endpoint
@api_router.get("/users", response_model=List[UserListItem])
async def get_users(current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]:
        raise HTTPException(status_code=403, detail="Access denied")

    query = {}
    if current_user.role in [UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]:
        query["tenant_id"] = current_user.tenant_id

    users = await db.users.find(query, {"_id": 0}).to_list(1000)
    # Never send the hash itself, only whether one exists
    return [UserListItem(**{**u, "has_password": bool(u.get("password_hash"))}) for u in users]

def _resolve_employee_tenant(current_user: User, requested_tenant_id: Optional[str]) -> str:
    """Tenant admins always act on their own tenant; super admins must name one."""
    if current_user.role == UserRole.SUPER_ADMIN:
        if not requested_tenant_id:
            raise HTTPException(status_code=400, detail="Tenant is required")
        return requested_tenant_id
    return current_user.tenant_id

async def _insert_employee(*, email: str, first_name: str, last_name: str, employee_id: Optional[str],
                           role: UserRole, tenant_id: str, group_id: Optional[str], password: Optional[str]) -> User:
    """Validate and insert one employee. Raises HTTPException on any rule violation."""
    email = email.strip()
    if await db.users.find_one({"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}}, {"_id": 0, "id": 1}):
        raise HTTPException(status_code=400, detail="Email already registered")
    employee_id = (employee_id or "").strip() or None
    if employee_id and await db.users.find_one({"tenant_id": tenant_id, "employee_id": employee_id}, {"_id": 0, "id": 1}):
        raise HTTPException(status_code=400, detail="Employee ID already in use")
    if password:
        validate_password_strength(password)
    await check_tier_limit(tenant_id, "users")
    first_name, last_name = first_name.strip(), last_name.strip()
    user = User(
        email=email, first_name=first_name, last_name=last_name,
        name=f"{first_name} {last_name}".strip(), employee_id=employee_id,
        role=role, tenant_id=tenant_id, group_id=group_id or None,
    )
    doc = user.model_dump()
    # No password: empty hash, so login is impossible until one is set or a reset link is used
    doc["password_hash"] = hash_password(password) if password else ""
    await db.users.insert_one(doc)
    return user

@api_router.post("/users")
async def create_employee(data: EmployeeCreate, current_user: User = Depends(get_current_user)):
    """Add one employee. Password is optional."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    if data.role == UserRole.SUPER_ADMIN and current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Cannot create super admin accounts")
    tenant_id = _resolve_employee_tenant(current_user, data.tenant_id)
    if data.group_id and not await db.groups.find_one({"id": data.group_id, "tenant_id": tenant_id}, {"_id": 0, "id": 1}):
        raise HTTPException(status_code=400, detail="Group not found")
    user = await _insert_employee(
        email=data.email, first_name=data.first_name, last_name=data.last_name, employee_id=data.employee_id,
        role=data.role, tenant_id=tenant_id, group_id=data.group_id, password=data.password,
    )
    set_password_url = None
    if not data.password:
        reset_token = str(uuid.uuid4())
        await db.password_resets.insert_one({
            "token": reset_token, "user_id": user.id, "email": user.email,
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
            "used": False, "created_at": datetime.now(timezone.utc).isoformat(),
        })
        set_password_url = f"{FRONTEND_URL}/reset-password?token={reset_token}"
    mailer.run_in_background(notifications.send_welcome(user.name, user.email, set_password_url))
    return {"message": "Employee added successfully", "user": user, "has_password": bool(data.password)}

BULK_EMPLOYEE_MAX_ROWS = 1000
BULK_EMPLOYEE_MAX_BYTES = 2 * 1024 * 1024

@api_router.get("/users/import/template")
async def download_employee_import_template(current_user: User = Depends(get_current_user)):
    """CSV template for bulk employee import."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    import io, csv as csv_module
    output = io.StringIO()
    writer = csv_module.writer(output)
    writer.writerow(["first_name", "last_name", "email", "employee_id", "role", "group", "password"])
    writer.writerow(["Asha", "Mehta", "asha.mehta@example.com", "EMP-001", "employee", "", ""])
    writer.writerow(["Ravi", "Shah", "ravi.shah@example.com", "EMP-002", "asset_manager", "IT Team", ""])
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=employee_import_template.csv"},
    )

@api_router.post("/users/import")
async def import_employees(
    file: UploadFile = File(...),
    tenant_id: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
):
    """Bulk-create employees from a CSV/Excel file. Password column is optional per row."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    target_tenant = _resolve_employee_tenant(current_user, tenant_id)

    content = await file.read()
    if len(content) > BULK_EMPLOYEE_MAX_BYTES:
        raise HTTPException(status_code=400, detail="File is too large (max 2 MB)")
    filename = (file.filename or "").lower()
    rows: list = []
    try:
        if filename.endswith(".csv"):
            import io, csv as csv_module
            reader = csv_module.DictReader(io.StringIO(content.decode("utf-8-sig", errors="replace")))
            rows = list(reader)
        elif filename.endswith(".xlsx"):
            import io, openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True)
            headers = None
            for row in wb.active.iter_rows(values_only=True):
                if headers is None:
                    headers = [str(h).strip() if h is not None else "" for h in row]
                    continue
                rows.append(dict(zip(headers, [str(c).strip() if c is not None else "" for c in row])))
        else:
            raise HTTPException(status_code=400, detail="Only .csv and .xlsx files are supported")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to parse file: {str(e)}")
    if len(rows) > BULK_EMPLOYEE_MAX_ROWS:
        raise HTTPException(status_code=400, detail=f"Too many rows (max {BULK_EMPLOYEE_MAX_ROWS} per import)")

    def cell(row: dict, *names: str) -> str:
        norm = {re.sub(r"[\s_-]+", "", str(k or "").lower()): v for k, v in row.items()}
        for n in names:
            v = norm.get(re.sub(r"[\s_-]+", "", n.lower()))
            if v not in (None, ""):
                return str(v).strip()
        return ""

    groups = await db.groups.find({"tenant_id": target_tenant}, {"_id": 0, "id": 1, "name": 1}).to_list(1000)
    group_map = {g["name"].strip().lower(): g["id"] for g in groups}
    email_adapter = TypeAdapter(EmailStr)
    allowed_roles = {r.value for r in UserRole if r != UserRole.SUPER_ADMIN}

    created, errors, warnings, seen_emails = 0, [], [], set()
    for i, row in enumerate(rows, start=2):
        if not any(str(v or "").strip() for v in row.values()):
            continue
        first, last = cell(row, "first_name", "First Name"), cell(row, "last_name", "Last Name")
        if not first and not last:
            full = cell(row, "name", "full_name")
            first, _, last = full.partition(" ")
        email = cell(row, "email", "Email Address")
        if not first or not email:
            errors.append(f"Row {i}: first name and email are required")
            continue
        last = last or "-"
        try:
            email = str(email_adapter.validate_python(email))
        except Exception:
            errors.append(f"Row {i}: '{email}' is not a valid email")
            continue
        if email.lower() in seen_emails:
            errors.append(f"Row {i}: {email} appears more than once in the file")
            continue
        role = (cell(row, "role") or "employee").lower().replace(" ", "_")
        if role not in allowed_roles:
            errors.append(f"Row {i}: unknown role '{role}'")
            continue
        group_name = cell(row, "group", "group_name")
        group_id = group_map.get(group_name.lower()) if group_name else None
        if group_name and not group_id:
            # Group is optional: still import the employee, just without a group
            warnings.append(f"Row {i} ({email}): group '{group_name}' not found, imported without a group")
        try:
            await _insert_employee(
                email=email, first_name=first, last_name=last, employee_id=cell(row, "employee_id", "Employee ID"),
                role=UserRole(role), tenant_id=target_tenant,
                group_id=group_id,
                password=cell(row, "password") or None,
            )
            seen_emails.add(email.lower())
            created += 1
        except HTTPException as e:
            errors.append(f"Row {i} ({email}): {e.detail}")
    await write_audit_log(current_user.id, "bulk_create", "user", "import", f"Imported {created} employees", tenant_id=target_tenant)
    return {"created": created, "skipped": len(errors), "errors": errors, "warnings": warnings}

async def _get_manageable_user(user_id: str, current_user: User, manages: str = "passwords") -> dict:
    """Load a user the caller may manage (404 rather than 403 across tenants)."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    target = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if current_user.role == UserRole.TENANT_ADMIN:
        if target.get("tenant_id") != current_user.tenant_id:
            raise HTTPException(status_code=404, detail="User not found")
        if target["role"] in ["tenant_admin", "super_admin"] and target["id"] != current_user.id:
            raise HTTPException(status_code=403, detail=f"Cannot manage {manages} of admin accounts")
    return target

@api_router.put("/users/{user_id}/password")
async def admin_set_password(user_id: str, data: AdminSetPassword, current_user: User = Depends(get_current_user)):
    """Admin sets or replaces an employee's password (also used to give a password-less employee their first one)."""
    target = await _get_manageable_user(user_id, current_user)
    validate_password_strength(data.new_password)
    await db.users.update_one({"id": user_id}, {"$set": {"password_hash": hash_password(data.new_password)}})
    invalidate_user_cache(user_id)
    await write_audit_log(current_user.id, "change_password", "user", user_id, f"Password set for {target['email']}", tenant_id=target.get("tenant_id"))
    return {"message": "Password updated"}

@api_router.put("/users/{user_id}/email")
async def admin_set_email(user_id: str, data: AdminSetEmail, current_user: User = Depends(get_current_user)):
    """Change a user's sign-in email. The password is untouched; they sign in with the new address."""
    target = await _get_manageable_user(user_id, current_user, manages="email addresses")
    new_email = data.email.strip()
    old_email = target.get("email", "")
    if new_email == old_email:
        raise HTTPException(status_code=400, detail="This is already the user's email address")
    clash = await db.users.find_one(
        {"email": {"$regex": f"^{re.escape(new_email)}$", "$options": "i"}, "id": {"$ne": user_id}},
        {"_id": 0, "id": 1},
    )
    if clash:
        raise HTTPException(status_code=400, detail="Email already registered")
    await db.users.update_one({"id": user_id}, {"$set": {"email": new_email}})
    invalidate_user_cache(user_id)
    # Any live reset link was emailed to the old address, so retire it
    await db.password_resets.update_many({"user_id": user_id, "used": False}, {"$set": {"used": True}})
    await write_audit_log(
        current_user.id, "update", "user", user_id,
        f"Email changed from {old_email} to {new_email}", tenant_id=target.get("tenant_id"),
    )
    return {"message": "Email updated", "email": new_email}

@api_router.post("/users/{user_id}/password-reset-link")
async def admin_send_reset_link(user_id: str, current_user: User = Depends(get_current_user)):
    """Email the employee a one-hour reset link; the link is also returned so the admin can share it by hand."""
    target = await _get_manageable_user(user_id, current_user)
    reset_token = str(uuid.uuid4())
    await db.password_resets.insert_one({
        "token": reset_token,
        "user_id": target["id"],
        "email": target["email"],
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "used": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    email_sent = await send_reset_email(to_email=target["email"], reset_token=reset_token, user_name=target.get("name", ""))
    await write_audit_log(current_user.id, "update", "user", user_id, f"Password reset link sent to {target['email']}", tenant_id=target.get("tenant_id"))
    return {
        "message": "Reset link emailed" if email_sent else "Email could not be sent. Share the link manually.",
        "email_sent": email_sent,
        "reset_link": f"{FRONTEND_URL}/reset-password?token={reset_token}",
    }

@api_router.delete("/users/{user_id}")
async def delete_user(user_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")

    if current_user.id == user_id:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")

    target_user = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")

    if current_user.role == UserRole.TENANT_ADMIN:
        if target_user["tenant_id"] != current_user.tenant_id:
            raise HTTPException(status_code=403, detail="Access denied")
        if target_user["role"] in ["tenant_admin", "super_admin"]:
            raise HTTPException(status_code=403, detail="Cannot delete admin accounts")

    if await db.assets.find_one(_held_query(user_id), {"_id": 0, "id": 1}):
        raise HTTPException(status_code=409, detail="This user still holds assets. Offboard them (take back their assets) before deleting.")
    if await db.tickets.find_one({"assigned_to": user_id, "status": {"$in": ["open", "in_progress"]}}, {"_id": 0, "id": 1}):
        raise HTTPException(status_code=409, detail="This user has open tickets assigned. Reassign them before deleting.")

    await db.users.delete_one({"id": user_id})
    invalidate_user_cache(user_id)
    return {"message": "User deleted successfully"}

# Group endpoints
@api_router.post("/groups", response_model=Group)
async def create_group(group_data: GroupCreate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    if current_user.role == UserRole.TENANT_ADMIN and group_data.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Cannot create groups for other tenants")
    
    if current_user.role == UserRole.SUPER_ADMIN:
        await _validate_tenant_ref(group_data.tenant_id)
    group = Group(**group_data.model_dump())
    await db.groups.insert_one(group.model_dump())
    return group

@api_router.get("/groups", response_model=List[Group])
async def get_groups(current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    query = {}
    if current_user.role == UserRole.TENANT_ADMIN:
        query["tenant_id"] = current_user.tenant_id
    
    groups = await db.groups.find(query, {"_id": 0}).to_list(1000)
    return [Group(**g) for g in groups]

@api_router.get("/groups/{group_id}", response_model=Group)
async def get_group(group_id: str, current_user: User = Depends(get_current_user)):
    group = await db.groups.find_one({"id": group_id}, {"_id": 0})
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    
    if current_user.role == UserRole.TENANT_ADMIN and group["tenant_id"] != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Access denied")
    
    return Group(**group)

@api_router.patch("/groups/{group_id}", response_model=Group)
async def update_group(group_id: str, permissions: List[str], current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    group = await db.groups.find_one({"id": group_id}, {"_id": 0})
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    
    if current_user.role == UserRole.TENANT_ADMIN and group["tenant_id"] != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Access denied")
    
    await db.groups.update_one({"id": group_id}, {"$set": {"permissions": permissions}})
    updated_group = await db.groups.find_one({"id": group_id}, {"_id": 0})
    return Group(**updated_group)

@api_router.delete("/groups/{group_id}")
async def delete_group(group_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    group = await db.groups.find_one({"id": group_id}, {"_id": 0})
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    
    if current_user.role == UserRole.TENANT_ADMIN and group["tenant_id"] != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Access denied")
    
    # Check if any users are assigned to this group
    user_count = await db.users.count_documents({"group_id": group_id})
    if user_count > 0:
        raise HTTPException(status_code=400, detail=f"Cannot delete group: {user_count} user(s) are assigned to it. Reassign them first.")
    
    wf_count = await db.approval_workflows.count_documents({"$or": [{"checker_group_id": group_id}, {"approver_group_id": group_id}]})
    if wf_count > 0:
        raise HTTPException(status_code=400, detail=f"Cannot delete group: {wf_count} approval workflow(s) use it. Change or remove those workflows first.")

    await db.groups.delete_one({"id": group_id})
    return {"message": "Group deleted"}

# Approval Workflow endpoints
@api_router.post("/approval-workflows", response_model=ApprovalWorkflow)
async def create_approval_workflow(workflow_data: ApprovalWorkflowCreate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    if current_user.role == UserRole.TENANT_ADMIN and workflow_data.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Cannot create workflows for other tenants")
    
    workflow = ApprovalWorkflow(**workflow_data.model_dump())
    await db.approval_workflows.insert_one(workflow.model_dump())
    return workflow

@api_router.get("/approval-workflows", response_model=List[ApprovalWorkflow])
async def get_approval_workflows(current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    query = {}
    if current_user.role in [UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        query["tenant_id"] = current_user.tenant_id
    
    workflows = await db.approval_workflows.find(query, {"_id": 0}).to_list(1000)
    return [ApprovalWorkflow(**w) for w in workflows]

# Enhanced order approval with maker-checker-approver
@api_router.post("/orders/{order_id}/checker-approve")
async def checker_approve_order(order_id: str, comments: str = "", current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")

    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    _assert_same_tenant(current_user, order.get("tenant_id"))

    # Validate: order must be in pending stage before checker can act
    if order.get("status") != OrderStatus.PENDING:
        raise HTTPException(status_code=400, detail="Only pending orders can be checker-approved")
    if order.get("approval_stage") == ApprovalStage.CHECKER:
        raise HTTPException(status_code=400, detail="Order already has checker approval")

    update_data = {
        "approval_stage": ApprovalStage.CHECKER,
        "checker_approved_by": current_user.id,
        "checker_approved_date": datetime.now(timezone.utc).isoformat()
    }
    
    await db.orders.update_one({"id": order_id}, {"$set": update_data})
    
    # Log approval history
    history = ApprovalHistory(
        entity_id=order_id,
        entity_type="order",
        stage=ApprovalStage.CHECKER,
        status=ApprovalStatus.APPROVED,
        approved_by=current_user.id,
        comments=comments
    )
    await db.approval_history.insert_one(history.model_dump())
    
    mailer.run_in_background(notifications.notify_order_event(db, order_id, "checker_approved"))

    updated_order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    return Order(**updated_order)

@api_router.post("/orders/{order_id}/approver-approve")
async def approver_approve_order(order_id: str, comments: str = "", current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    _assert_same_tenant(current_user, order.get("tenant_id"))

    # Validate stage: checker must have approved before approver can act
    workflow = await db.approval_workflows.find_one(
        {"tenant_id": order.get("tenant_id"), "entity_type": "order"}, {"_id": 0}
    )
    if workflow and workflow.get("requires_checker") and order.get("approval_stage") != ApprovalStage.CHECKER:
        raise HTTPException(status_code=400, detail="Checker approval required before final approval")
    if order.get("status") != OrderStatus.PENDING:
        raise HTTPException(status_code=400, detail=f"Order is already {order.get('status')} and cannot be approved")

    qty = order.get("quantity", 1)
    stock_result = await db.products.find_one_and_update(
        {"id": order["product_id"], "stock": {"$gte": qty}},
        {"$inc": {"stock": -qty}},
        return_document=True
    )
    if stock_result is None:
        raise HTTPException(status_code=409, detail="Insufficient stock — order cannot be approved")

    update_data = {
        "status": OrderStatus.APPROVED,
        "approval_stage": ApprovalStage.APPROVER,
        "approver_approved_by": current_user.id,
        "approver_approved_date": datetime.now(timezone.utc).isoformat(),
        "approved_by": current_user.id,
        "approval_date": datetime.now(timezone.utc).isoformat()
    }

    await db.orders.update_one({"id": order_id}, {"$set": update_data})
    
    # Log approval history
    history = ApprovalHistory(
        entity_id=order_id,
        entity_type="order",
        stage=ApprovalStage.APPROVER,
        status=ApprovalStatus.APPROVED,
        approved_by=current_user.id,
        comments=comments
    )
    await db.approval_history.insert_one(history.model_dump())
    
    mailer.run_in_background(notifications.notify_order_event(db, order_id, "approved"))

    updated_order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    return Order(**updated_order)

@api_router.post("/orders/{order_id}/reject")
async def reject_order(order_id: str, rejection_reason: str, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    _assert_same_tenant(current_user, order.get("tenant_id"))
    if order.get("status") not in (OrderStatus.PENDING, OrderStatus.APPROVED):
        raise HTTPException(status_code=400, detail=f"A {order.get('status')} order cannot be rejected")
    if order.get("status") == OrderStatus.APPROVED:
        # stock was reserved on approval - give it back
        await db.products.update_one({"id": order["product_id"]}, {"$inc": {"stock": order.get("quantity", 1)}})

    update_data = {
        "status": OrderStatus.REJECTED,
        "rejection_reason": rejection_reason
    }
    
    await db.orders.update_one({"id": order_id}, {"$set": update_data})
    
    # Log approval history
    stage = order.get("approval_stage") or ApprovalStage.MAKER
    history = ApprovalHistory(
        entity_id=order_id,
        entity_type="order",
        stage=stage,
        status=ApprovalStatus.REJECTED,
        approved_by=current_user.id,
        comments=rejection_reason
    )
    await db.approval_history.insert_one(history.model_dump())
    
    mailer.run_in_background(notifications.notify_order_event(db, order_id, "rejected", rejection_reason))

    updated_order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    return Order(**updated_order)

@api_router.get("/orders/{order_id}/available-units", response_model=List[Asset])
async def get_order_available_units(order_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")

    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if current_user.role != UserRole.SUPER_ADMIN and order["tenant_id"] != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Access denied")

    units = await db.assets.find({
        "tenant_id": order["tenant_id"],
        "product_id": order["product_id"],
        "status": AssetStatus.AVAILABLE,
        "is_deleted": {"$ne": True}
    }, {"_id": 0}).sort("created_at", 1).to_list(200)
    return [Asset(**u) for u in units]

@api_router.post("/orders/{order_id}/dispatch", response_model=Order)
async def dispatch_order(order_id: str, dispatch: OrderDispatch, current_user: User = Depends(get_current_user)):
    """Hand a specific in-store asset unit to the employee behind an approved order."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")

    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if current_user.role != UserRole.SUPER_ADMIN and order["tenant_id"] != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Access denied")
    if order["status"] != OrderStatus.APPROVED:
        raise HTTPException(status_code=400, detail="Only approved orders can be dispatched")
    if order.get("dispatched_asset_id"):
        raise HTTPException(status_code=400, detail="Order has already been dispatched")

    base_filter = {
        "tenant_id": order["tenant_id"],
        "product_id": order["product_id"],
        "status": AssetStatus.AVAILABLE,
        "is_deleted": {"$ne": True}
    }

    destination = dispatch.location.strip()
    claim_fields = {
        "assigned_to": order["user_id"],
        "assigned_date": datetime.now(timezone.utc).isoformat(),
        "status": AssetStatus.ASSIGNED
    }
    if destination:
        claim_fields["location"] = destination  # the unit now lives at the dispatch destination

    if dispatch.asset_id:
        # Atomically claim the requested unit — fails if another dispatch beat us to it
        asset = await db.assets.find_one_and_update(
            {**base_filter, "id": dispatch.asset_id},
            {"$set": claim_fields},
            return_document=True,
            projection={"_id": 0}
        )
        if asset is None:
            raise HTTPException(status_code=409, detail="Selected unit is no longer available in store")
    else:
        # Auto-pick the oldest available unit of this product
        candidate = await db.assets.find_one(base_filter, {"_id": 0}, sort=[("created_at", 1)])
        if candidate is None:
            raise HTTPException(status_code=409, detail="No available units in store for this product")
        asset = await db.assets.find_one_and_update(
            {**base_filter, "id": candidate["id"]},
            {"$set": claim_fields},
            return_document=True,
            projection={"_id": 0}
        )
        if asset is None:
            raise HTTPException(status_code=409, detail="No available units in store for this product")

    recipient_name = (await _user_names([order["user_id"]])).get(order["user_id"], order["user_id"])
    await _record_history(
        asset["id"], "dispatched", current_user.id,
        f"Dispatched from store to {recipient_name} against Order {order_id[:8]}" + (f" — destination: {destination}" if destination else ""),
        to_user_id=order["user_id"],
    )

    update_data = {
        "status": OrderStatus.FULFILLED,
        "dispatched_asset_id": asset["id"],
        "dispatched_asset_tag": asset.get("asset_tag"),
        "dispatched_at": datetime.now(timezone.utc).isoformat(),
        "dispatched_by": current_user.id,
        "dispatched_location": destination or None
    }
    await db.orders.update_one({"id": order_id}, {"$set": update_data})

    recipient = await db.users.find_one({"id": order["user_id"]}, {"_id": 0, "email": 1, "name": 1})
    if recipient and recipient.get("email"):
        product = await db.products.find_one({"id": order["product_id"]}, {"_id": 0, "name": 1})
        product_name = product["name"] if product else "your item"
        await send_alert_email(
            recipient["email"],
            f"📦 {product_name} Dispatched",
            [f"Unit {asset.get('asset_tag', asset['id'][:8])} (S/N: {asset.get('serial_number', 'N/A')}) has been dispatched to you."]
            + ([f"Destination: {destination}"] if destination else []),
            "Your order has been fulfilled and dispatched from store:"
        )

    mailer.run_in_background(notifications.notify_order_event(db, order_id, "dispatched", asset.get("asset_tag", "")))

    updated_order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    return Order(**updated_order)

@api_router.post("/orders/{order_id}/confirm-received", response_model=Order)
async def confirm_order_received(order_id: str, current_user: User = Depends(get_current_user)):
    """The person who raised the order (or a manager) confirms the dispatched unit has arrived."""
    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order or (current_user.role != UserRole.SUPER_ADMIN and order.get("tenant_id") != current_user.tenant_id):
        raise HTTPException(status_code=404, detail="Order not found")
    is_manager = current_user.role in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]
    if order.get("user_id") != current_user.id and not is_manager:
        raise HTTPException(status_code=403, detail="Access denied")
    if not order.get("dispatched_asset_id"):
        raise HTTPException(status_code=400, detail="This order has not been dispatched yet")
    if order.get("received_at"):
        raise HTTPException(status_code=400, detail="Already confirmed as received")
    await db.orders.update_one({"id": order_id}, {"$set": {
        "received_at": datetime.now(timezone.utc).isoformat(), "received_by": current_user.id}})
    await _record_history(order["dispatched_asset_id"], "received", current_user.id,
                          f"Receipt confirmed for Order {order_id[:8]}", to_user_id=order.get("user_id"))
    mailer.run_in_background(notifications.notify_order_received(db, order_id, current_user.name))
    updated = await db.orders.find_one({"id": order_id}, {"_id": 0})
    return Order(**updated)

@api_router.get("/approval-history/{entity_id}")
async def get_approval_history(entity_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN:
        order = await db.orders.find_one({"id": entity_id}, {"_id": 0, "tenant_id": 1, "user_id": 1})
        if order and (order.get("tenant_id") != current_user.tenant_id
                      or (current_user.role == UserRole.EMPLOYEE and order.get("user_id") != current_user.id)):
            raise HTTPException(status_code=403, detail="Access denied")
    history = await db.approval_history.find({"entity_id": entity_id}, {"_id": 0}).to_list(100)
    return [ApprovalHistory(**h) for h in history]

# Maintenance Schedule endpoints
@api_router.post("/maintenance", response_model=MaintenanceSchedule)
async def create_maintenance(maintenance_data: MaintenanceScheduleCreate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    asset = await _get_asset_for_user(maintenance_data.asset_id, current_user)

    maintenance = MaintenanceSchedule(
        **maintenance_data.model_dump(),
        tenant_id=asset["tenant_id"]
    )
    await db.maintenance_schedules.insert_one(maintenance.model_dump())
    mailer.run_in_background(notifications.notify_maintenance(db, maintenance.id, "scheduled", current_user.id))
    return maintenance

@api_router.get("/maintenance", response_model=List[MaintenanceSchedule])
async def get_maintenance_schedules(asset_id: Optional[str] = None, current_user: User = Depends(get_current_user)):
    query = {}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id
    if current_user.role == UserRole.EMPLOYEE:
        query["assigned_to"] = current_user.id

    if asset_id:
        query["asset_id"] = asset_id

    schedules = await db.maintenance_schedules.find(query, {"_id": 0}).to_list(1000)
    return [MaintenanceSchedule(**s) for s in schedules]

@api_router.patch("/maintenance/{maintenance_id}", response_model=MaintenanceSchedule)
async def update_maintenance(maintenance_id: str, maintenance_update: MaintenanceScheduleUpdate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    maintenance = await db.maintenance_schedules.find_one({"id": maintenance_id}, {"_id": 0})
    if not maintenance:
        raise HTTPException(status_code=404, detail="Maintenance schedule not found")
    _assert_same_tenant(current_user, maintenance.get("tenant_id"))

    update_data = maintenance_update.model_dump(exclude_unset=True)
    await db.maintenance_schedules.update_one({"id": maintenance_id}, {"$set": update_data})
    
    updated = await db.maintenance_schedules.find_one({"id": maintenance_id}, {"_id": 0})
    return MaintenanceSchedule(**updated)

# Asset checkout/return endpoints
@api_router.post("/assets/{asset_id}/checkout", response_model=Asset)
async def checkout_asset(asset_id: str, checkout_data: AssetCheckout, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    asset = await _get_asset_for_user(asset_id, current_user)
    
    if asset["status"] not in [AssetStatus.AVAILABLE, AssetStatus.IN_USE]:
        raise HTTPException(status_code=400, detail="Asset not available for checkout")
    await _assert_user_in_tenant(checkout_data.checked_out_to, asset.get("tenant_id"), "Employee")
    
    update_data = {
        "status": AssetStatus.CHECKED_OUT,
        "checked_out_to": checkout_data.checked_out_to,
        "checkout_date": datetime.now(timezone.utc).isoformat(),
        "expected_return_date": checkout_data.expected_return_date,
        "actual_return_date": None
    }
    
    await db.assets.update_one({"id": asset_id}, {"$set": update_data})
    
    to_name = (await _user_names([checkout_data.checked_out_to])).get(checkout_data.checked_out_to, checkout_data.checked_out_to)
    await _record_history(
        asset_id, "checked_out", current_user.id,
        f"Checked out to {to_name}, expected return: {checkout_data.expected_return_date}",
        from_user_id=await _holder_of(asset), to_user_id=checkout_data.checked_out_to,
    )
    
    updated_asset = await db.assets.find_one({"id": asset_id}, {"_id": 0})
    return Asset(**updated_asset)

@api_router.post("/assets/{asset_id}/return", response_model=Asset)
async def return_asset(asset_id: str, return_data: AssetReturn, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    
    asset = await _get_asset_for_user(asset_id, current_user)
    
    if asset["status"] != AssetStatus.CHECKED_OUT:
        raise HTTPException(status_code=400, detail="Asset is not checked out")
    
    now_dt = datetime.now(timezone.utc)
    fine_amount = 0.0
    days_overdue = 0
    expected_return = asset.get("expected_return_date")
    if expected_return:
        try:
            due_dt = datetime.fromisoformat(expected_return.replace("Z", "+00:00"))
            if due_dt.tzinfo is None:
                due_dt = due_dt.replace(tzinfo=timezone.utc)
            if now_dt > due_dt:
                days_overdue = (now_dt - due_dt).days
                fine_amount = round(days_overdue * return_data.daily_fine_rate, 2)
        except Exception:
            pass

    update_data = {
        "status": AssetStatus.AVAILABLE,
        "actual_return_date": now_dt.isoformat(),
        "return_condition": return_data.return_condition,
        "last_fine_amount": fine_amount,
        "last_days_overdue": days_overdue,
    }

    await db.assets.update_one({"id": asset_id}, {"$set": update_data, "$unset": {"checked_out_to": "", "assigned_to": ""}})

    notes_parts = [return_data.condition_notes or "Asset returned"]
    notes_parts.append(f"Condition: {return_data.return_condition}")
    if days_overdue > 0:
        notes_parts.append(f"Returned {days_overdue} day(s) late. Fine: ${fine_amount:.2f}")

    returned_by = asset.get("checked_out_to")
    if returned_by:
        returned_name = (await _user_names([returned_by])).get(returned_by, returned_by)
        notes_parts.insert(0, f"Returned by {returned_name}")
    await _record_history(asset_id, "returned", current_user.id, " | ".join(notes_parts),
                          from_user_id=returned_by)

    mailer.run_in_background(notifications.notify_asset_returned(db, asset_id, returned_by, return_data.return_condition, days_overdue))

    updated_asset = await db.assets.find_one({"id": asset_id}, {"_id": 0})
    result = Asset(**updated_asset).model_dump()
    result["days_overdue"] = days_overdue
    result["fine_amount"] = fine_amount
    return result

# Asset depreciation calculation
@api_router.get("/assets/{asset_id}/depreciation")
async def calculate_depreciation(asset_id: str, current_user: User = Depends(get_current_user)):
    asset = await _get_asset_for_user(asset_id, current_user)
    
    if not asset.get("purchase_date") or not asset.get("purchase_price"):
        return {"current_value": asset.get("purchase_price", 0), "depreciation": 0, "years": 0}
    
    purchase_date = datetime.fromisoformat(asset["purchase_date"].replace('Z', '+00:00'))
    if purchase_date.tzinfo is None:
        purchase_date = purchase_date.replace(tzinfo=timezone.utc)
    years_owned = (datetime.now(timezone.utc) - purchase_date).days / 365.25
    
    purchase_price = asset.get("purchase_price", 0)
    salvage_value = asset.get("salvage_value", 0)
    depreciation_rate = asset.get("depreciation_rate", 20) / 100
    method = asset.get("depreciation_method", "straight_line")
    
    if method == "straight_line":
        annual_depreciation = (purchase_price - salvage_value) * depreciation_rate
        total_depreciation = min(annual_depreciation * years_owned, purchase_price - salvage_value)
        current_value = max(purchase_price - total_depreciation, salvage_value)
    elif method == "declining_balance":
        current_value = purchase_price * ((1 - depreciation_rate) ** years_owned)
        current_value = max(current_value, salvage_value)
        total_depreciation = purchase_price - current_value
    else:
        current_value = purchase_price
        total_depreciation = 0
    
    # Update current value in database
    await db.assets.update_one({"id": asset_id}, {"$set": {"current_value": current_value}})
    
    return {
        "asset_id": asset_id,
        "purchase_price": purchase_price,
        "current_value": round(current_value, 2),
        "total_depreciation": round(total_depreciation, 2),
        "years_owned": round(years_owned, 2),
        "depreciation_method": method,
        "annual_depreciation_rate": asset.get("depreciation_rate", 20)
    }

# Warranty expiry check
@api_router.get("/search")
async def global_search(q: str = Query("", max_length=100), current_user: User = Depends(get_current_user)):
    """One search over assets, tickets, people and orders, limited to what the caller may see (5 per kind)."""
    q = q.strip()
    if len(q) < 2:
        return {"assets": [], "tickets": [], "users": [], "orders": []}
    rx = {"$regex": re.escape(q), "$options": "i"}
    is_super = current_user.role == UserRole.SUPER_ADMIN
    is_employee = current_user.role == UserRole.EMPLOYEE
    can_see_people = current_user.role in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]
    tenant = {} if is_super else {"tenant_id": current_user.tenant_id}

    asset_q = {**tenant, "is_deleted": {"$ne": True}, "$or": [{"asset_tag": rx}, {"serial_number": rx}, {"name": rx}]}
    if is_employee:
        asset_q["assigned_to"] = current_user.id
    ticket_q = {**tenant, "$or": [{"title": rx}, {"ticket_number": rx}]}
    if is_employee:
        ticket_q["created_by"] = current_user.id

    async def find_assets():
        return await db.assets.find(asset_q, {"_id": 0, "id": 1, "asset_tag": 1, "serial_number": 1, "status": 1}).limit(5).to_list(5)

    async def find_tickets():
        return await db.tickets.find(ticket_q, {"_id": 0, "id": 1, "ticket_number": 1, "title": 1, "status": 1}).limit(5).to_list(5)

    async def find_users():
        if not can_see_people:
            return []
        return await db.users.find({**tenant, "$or": [{"name": rx}, {"email": rx}, {"employee_id": rx}]},
                                   {"_id": 0, "id": 1, "name": 1, "email": 1}).limit(5).to_list(5)

    async def find_orders():
        prods = await db.products.find({"name": rx, "is_deleted": {"$ne": True}}, {"_id": 0, "id": 1, "name": 1}).limit(20).to_list(20)
        names = {p["id"]: p["name"] for p in prods}
        order_q = {**tenant, "$or": [{"product_id": {"$in": list(names)}}, {"id": {"$regex": "^" + re.escape(q.lower())}}]}
        if is_employee:
            order_q["user_id"] = current_user.id
        orders = await db.orders.find(order_q, {"_id": 0, "id": 1, "product_id": 1, "status": 1, "quantity": 1}).limit(5).to_list(5)
        missing = [o["product_id"] for o in orders if o["product_id"] not in names]
        if missing:
            for p in await db.products.find({"id": {"$in": missing}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(missing)):
                names[p["id"]] = p["name"]
        return [{**o, "product_name": names.get(o["product_id"], "Product")} for o in orders]

    assets, tickets, users, orders = await asyncio.gather(find_assets(), find_tickets(), find_users(), find_orders())
    return {"assets": assets, "tickets": tickets, "users": users, "orders": orders}

# ═══════════════════════════════════════════════════════════════════════════
# STOCK-TAKE (physical audit of a location by scanning assets)
# ═══════════════════════════════════════════════════════════════════════════

class AuditCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    location: str = Field(..., min_length=1, max_length=300)

class AuditScan(BaseModel):
    code: str = Field(..., min_length=1, max_length=200)

def _audit_manager(user: User) -> None:
    if user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")

async def _get_audit_for_user(audit_id: str, user: User) -> dict:
    audit = await db.stock_audits.find_one({"id": audit_id}, {"_id": 0})
    if not audit or (user.role != UserRole.SUPER_ADMIN and audit.get("tenant_id") != user.tenant_id):
        raise HTTPException(status_code=404, detail="Stock-take not found")
    return audit

def _audit_summary(audit: dict) -> dict:
    """Work out what was found, what is missing and what turned up that does not belong, from the stored scans."""
    expected = audit.get("expected", [])
    scanned = audit.get("scanned", [])
    scanned_ids = {x["asset_id"] for x in scanned}
    found = [x for x in scanned if x.get("expected")]
    unexpected = [x for x in scanned if not x.get("expected")]
    missing = [e for e in expected if e["id"] not in scanned_ids]
    return {"expected_count": len(expected), "found_count": len(found), "missing_count": len(missing),
            "unexpected_count": len(unexpected), "unknown_count": len(audit.get("unknown", [])),
            "found": found, "missing": missing, "unexpected": unexpected, "unknown": audit.get("unknown", [])}

_AUDIT_HEADER_FIELDS = ("id", "name", "location", "status", "created_by_name", "created_at", "completed_at")

@api_router.post("/audits")
async def create_audit(body: AuditCreate, current_user: User = Depends(get_current_user)):
    """Start a stock-take: snapshot the assets the system says are at this location."""
    _audit_manager(current_user)
    location = body.location.strip()
    query = {**_tenant_scope(current_user), "is_deleted": {"$ne": True}, "status": {"$ne": AssetStatus.DISPOSED},
             "location": {"$regex": f"^{re.escape(location)}$", "$options": "i"}}
    assets = await db.assets.find(query, {"_id": 0, "id": 1, "asset_tag": 1, "serial_number": 1}).to_list(5000)
    audit = {
        "id": str(uuid.uuid4()), "tenant_id": current_user.tenant_id, "name": body.name.strip(), "location": location,
        "status": "open", "created_by": current_user.id, "created_by_name": current_user.name,
        "created_at": datetime.now(timezone.utc).isoformat(), "completed_at": None,
        "expected": [{"id": a["id"], "asset_tag": a.get("asset_tag", ""), "serial_number": a.get("serial_number", "")} for a in assets],
        "scanned": [], "unknown": [],
    }
    await db.stock_audits.insert_one(dict(audit))
    return {**{k: audit[k] for k in _AUDIT_HEADER_FIELDS}, "expected_count": len(assets)}

@api_router.get("/audits")
async def list_audits(current_user: User = Depends(get_current_user)):
    _audit_manager(current_user)
    audits = await db.stock_audits.find(_tenant_scope(current_user), {"_id": 0}).sort("created_at", -1).to_list(200)
    out = []
    for a in audits:
        summ = _audit_summary(a)
        out.append({**{k: a.get(k) for k in _AUDIT_HEADER_FIELDS},
                    **{k: summ[k] for k in ("expected_count", "found_count", "missing_count", "unexpected_count")}})
    return out

@api_router.get("/audits/{audit_id}")
async def get_audit(audit_id: str, current_user: User = Depends(get_current_user)):
    _audit_manager(current_user)
    audit = await _get_audit_for_user(audit_id, current_user)
    return {**{k: audit.get(k) for k in _AUDIT_HEADER_FIELDS}, **_audit_summary(audit)}

@api_router.post("/audits/{audit_id}/scan")
async def scan_audit(audit_id: str, body: AuditScan, current_user: User = Depends(get_current_user)):
    """Record one scanned code (asset id, tag or serial) against an open stock-take."""
    _audit_manager(current_user)
    audit = await _get_audit_for_user(audit_id, current_user)
    if audit["status"] != "open":
        raise HTTPException(status_code=400, detail="This stock-take is already completed")
    code = body.code.strip()
    ci = {"$regex": f"^{re.escape(code)}$", "$options": "i"}
    asset = await db.assets.find_one(
        {**_tenant_scope(current_user), "is_deleted": {"$ne": True}, "$or": [{"id": code}, {"serial_number": ci}, {"asset_tag": ci}]},
        {"_id": 0, "id": 1, "asset_tag": 1, "location": 1, "status": 1})
    now = datetime.now(timezone.utc).isoformat()
    if not asset:
        await db.stock_audits.update_one({"id": audit_id}, {"$addToSet": {"unknown": code}})
        return {"result": "unknown", "code": code}
    expected_ids = {e["id"] for e in audit.get("expected", [])}
    entry = {"asset_id": asset["id"], "asset_tag": asset.get("asset_tag", ""), "at": now, "by": current_user.id,
             "expected": asset["id"] in expected_ids, "system_location": asset.get("location") or ""}
    # the filter makes the push a no-op if the same asset was scanned a moment ago on another device
    res = await db.stock_audits.update_one({"id": audit_id, "scanned.asset_id": {"$ne": asset["id"]}}, {"$push": {"scanned": entry}})
    if res.modified_count == 0:
        return {"result": "duplicate", "asset_tag": entry["asset_tag"]}
    return {"result": "found" if entry["expected"] else "unexpected", "asset_tag": entry["asset_tag"],
            "system_location": entry["system_location"]}

@api_router.post("/audits/{audit_id}/complete")
async def complete_audit(audit_id: str, current_user: User = Depends(get_current_user)):
    _audit_manager(current_user)
    audit = await _get_audit_for_user(audit_id, current_user)
    if audit["status"] != "open":
        raise HTTPException(status_code=400, detail="This stock-take is already completed")
    await db.stock_audits.update_one({"id": audit_id}, {"$set": {"status": "completed", "completed_at": datetime.now(timezone.utc).isoformat()}})
    summary = _audit_summary(audit)
    await write_audit_log(current_user.id, "stock_take_complete", "audit", audit_id,
                          f"{audit['name']} @ {audit['location']}: {summary['found_count']} found, {summary['missing_count']} missing, "
                          f"{summary['unexpected_count']} unexpected", tenant_id=current_user.tenant_id)
    return {"message": "Stock-take completed"}

@api_router.delete("/audits/{audit_id}")
async def delete_audit(audit_id: str, current_user: User = Depends(get_current_user)):
    _audit_manager(current_user)
    await _get_audit_for_user(audit_id, current_user)
    await db.stock_audits.delete_one({"id": audit_id})
    return {"message": "Stock-take deleted"}

# ═══════════════════════════════════════════════════════════════════════════
# EMPLOYEE EXIT CHECKLIST (take back assets, then optionally deactivate the account)
# ═══════════════════════════════════════════════════════════════════════════

class OffboardRequest(BaseModel):
    returned_asset_ids: List[str] = []
    location: str = Field("", max_length=300)  # where the returned units are stored now
    notes: str = Field("", max_length=1000)
    deactivate: bool = False
    force: bool = False  # deactivate even though some assets were not handed back

async def _offboarding_target(user_id: str, current_user: User) -> dict:
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    target = await _scoped_employee(user_id, current_user)
    if target["id"] == current_user.id:
        raise HTTPException(status_code=400, detail="You cannot offboard yourself")
    if target.get("role") in ("super_admin", "tenant_admin") and current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only a super admin can offboard an admin account")
    return target

@api_router.get("/users/{user_id}/offboarding")
async def get_offboarding_checklist(user_id: str, current_user: User = Depends(get_current_user)):
    """Everything still tied to this person: assets they hold, open tickets, open orders and reservations."""
    target = await _offboarding_target(user_id, current_user)
    tenant = _tenant_scope(current_user)
    assets = await db.assets.find({**tenant, **_held_query(user_id)},
                                  {"_id": 0, "id": 1, "asset_tag": 1, "serial_number": 1, "status": 1, "product_id": 1,
                                   "location": 1, "expected_return_date": 1}).to_list(500)
    product_ids = list({a.get("product_id") for a in assets if a.get("product_id")})
    names = {p["id"]: p.get("name", "") for p in await db.products.find(
        {"id": {"$in": product_ids}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(product_ids) or 1)}
    open_tickets, open_orders, open_reservations = await asyncio.gather(
        db.tickets.count_documents({**tenant, "assigned_to": user_id, "status": {"$in": ["open", "in_progress"]}}),
        db.orders.count_documents({**tenant, "user_id": user_id, "status": {"$in": ["pending", "approved"]}}),
        db.reservations.count_documents({**tenant, "reserved_by": user_id, "status": {"$in": ["pending", "approved"]}}),
    )
    return {
        "user": {"id": target["id"], "name": target.get("name"), "email": target.get("email"),
                 "role": target.get("role"), "status": target.get("status", "active")},
        "assets": [{**a, "product_name": names.get(a.get("product_id"), "")} for a in assets],
        "open_tickets": open_tickets, "open_orders": open_orders, "open_reservations": open_reservations,
    }

@api_router.post("/users/{user_id}/offboard")
async def offboard_user(user_id: str, body: OffboardRequest, current_user: User = Depends(get_current_user)):
    """Take back the ticked assets (they return to store), and optionally deactivate the account."""
    target = await _offboarding_target(user_id, current_user)
    if body.deactivate and current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Only an admin can deactivate an account")
    tenant = _tenant_scope(current_user)
    now = datetime.now(timezone.utc).isoformat()
    destination = body.location.strip()

    returned, skipped = [], []
    for asset_id in dict.fromkeys(body.returned_asset_ids):
        fields = {"status": AssetStatus.AVAILABLE, "actual_return_date": now}
        if destination:
            fields["location"] = destination
        # The held-by-this-user filter is part of the write, so an asset someone else just took is never reset.
        asset = await db.assets.find_one_and_update(
            {**tenant, **_held_query(user_id), "id": asset_id},
            {"$set": fields, "$unset": {"assigned_to": "", "checked_out_to": "", "expected_return_date": ""}},
            projection={"_id": 0, "id": 1, "asset_tag": 1})
        if asset is None:
            skipped.append(asset_id)
            continue
        returned.append(asset)
        await _record_history(asset["id"], "returned", current_user.id,
                              f"Taken back at offboarding of {target.get('name') or user_id}" + (f" — {body.notes}" if body.notes else ""),
                              from_user_id=user_id)

    remaining = await db.assets.find({**tenant, **_held_query(user_id)}, {"_id": 0, "asset_tag": 1}).to_list(500)
    if body.deactivate:
        if remaining and not body.force:
            raise HTTPException(status_code=409, detail="Still holding: " + ", ".join(a.get("asset_tag", "?") for a in remaining)
                                + ". Take them back first, or choose to deactivate anyway.")
        await db.users.update_one({"id": user_id}, {"$set": {"status": "inactive"}})
        invalidate_user_cache(user_id)
    await write_audit_log(current_user.id, "offboard", "user", user_id,
                          f"{len(returned)} asset(s) taken back, {len(remaining)} still held" + (", account deactivated" if body.deactivate else ""),
                          tenant_id=current_user.tenant_id)
    mailer.run_in_background(notifications.notify_offboarding(
        db, user_id, [a.get("asset_tag", "") for a in returned], [a.get("asset_tag", "?") for a in remaining], bool(body.deactivate), current_user.id))
    return {"returned": len(returned), "skipped": skipped, "still_holding": [a.get("asset_tag") for a in remaining],
            "deactivated": bool(body.deactivate)}

@api_router.get("/assets/warranty/expiring")
async def get_expiring_warranties(days: int = 30, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    query = {"is_deleted": {"$ne": True}}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id

    assets = await db.assets.find(query, {"_id": 0, "photo_url": 0}).to_list(1000)

    expiring = []
    current_date = datetime.now(timezone.utc).date()
    threshold_date = current_date + timedelta(days=days)

    for asset in assets:
        warranty_end = _to_date(asset.get("warranty_end_date"))
        if warranty_end:
            if current_date <= warranty_end <= threshold_date:
                days_remaining = (warranty_end - current_date).days
                expiring.append({
                    **asset,
                    "days_until_expiry": days_remaining
                })
    
    return expiring

# ===== Subscription Tier Endpoints =====

async def seed_default_tiers():
    """Seed default subscription tiers if none exist"""
    count = await db.subscription_tiers.count_documents({})
    if count > 0:
        return
    
    default_tiers = [
        {
            "id": "tier-free",
            "name": "Free",
            "slug": "free",
            "description": "Get started with basic IT asset management",
            "sort_order": 0,
            "is_default": True,
            "price_monthly": 0.0,
            "currency": "INR",
            "limits": {
                "max_users": 3,
                "max_assets": 10,
                "max_orders_per_month": 5,
                "max_tickets_per_month": 10,
            },
            "allowed_features": ["products", "orders", "assets", "tickets"],
            "highlights": ["Up to 3 users", "10 assets", "5 orders/month", "10 tickets/month", "Basic catalog"],
            "created_at": datetime.now(timezone.utc).isoformat()
        },
        {
            "id": "tier-pro",
            "name": "Pro",
            "slug": "pro",
            "description": "For growing teams that need full IT lifecycle management",
            "sort_order": 1,
            "is_default": False,
            "price_monthly": 999.0,
            "currency": "INR",
            "limits": {
                "max_users": 25,
                "max_assets": 100,
                "max_orders_per_month": 50,
                "max_tickets_per_month": -1,
            },
            "allowed_features": ["products", "orders", "assets", "tickets", "users", "groups", "workflows"],
            "highlights": ["Up to 25 users", "100 assets", "50 orders/month", "Unlimited tickets", "Groups & Workflows", "White-label branding"],
            "created_at": datetime.now(timezone.utc).isoformat()
        },
        {
            "id": "tier-enterprise",
            "name": "Enterprise",
            "slug": "enterprise",
            "description": "Full-featured platform for large organizations",
            "sort_order": 2,
            "is_default": False,
            "price_monthly": 2999.0,
            "currency": "INR",
            "limits": {
                "max_users": -1,
                "max_assets": -1,
                "max_orders_per_month": -1,
                "max_tickets_per_month": -1,
            },
            "allowed_features": ["products", "orders", "assets", "tickets", "users", "groups", "workflows", "api_access", "priority_support"],
            "highlights": ["Unlimited users", "Unlimited assets", "Unlimited orders", "Unlimited tickets", "API access", "Priority support", "Custom integrations"],
            "created_at": datetime.now(timezone.utc).isoformat()
        }
    ]
    await db.subscription_tiers.insert_many(default_tiers)
    
    # Assign default tier to existing tenants that don't have one
    await db.tenants.update_many(
        {"subscription_tier_id": {"$exists": False}},
        {"$set": {"subscription_tier_id": "tier-free", "subscription_started_at": datetime.now(timezone.utc).isoformat()}}
    )
    await db.tenants.update_many(
        {"subscription_tier_id": None},
        {"$set": {"subscription_tier_id": "tier-free", "subscription_started_at": datetime.now(timezone.utc).isoformat()}}
    )

@api_router.get("/subscription-tiers")
async def get_subscription_tiers(current_user: User = Depends(get_current_user)):
    tiers = await db.subscription_tiers.find({}, {"_id": 0}).to_list(100)
    tiers.sort(key=lambda t: t.get("sort_order", 0))
    return tiers

@api_router.get("/subscription-tiers/{tier_id}")
async def get_subscription_tier(tier_id: str, current_user: User = Depends(get_current_user)):
    tier = await db.subscription_tiers.find_one({"id": tier_id}, {"_id": 0})
    if not tier:
        raise HTTPException(status_code=404, detail="Tier not found")
    return tier

@api_router.post("/subscription-tiers")
async def create_subscription_tier(tier_data: SubscriptionTierCreate, current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only super admins can manage tiers")
    
    existing = await db.subscription_tiers.find_one({"slug": tier_data.slug}, {"_id": 0})
    if existing:
        raise HTTPException(status_code=400, detail="Tier with this slug already exists")
    
    tier = SubscriptionTier(**tier_data.model_dump())
    await db.subscription_tiers.insert_one(tier.model_dump())
    return tier.model_dump()

@api_router.patch("/subscription-tiers/{tier_id}")
async def update_subscription_tier(tier_id: str, tier_update: SubscriptionTierUpdate, current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only super admins can manage tiers")
    
    tier = await db.subscription_tiers.find_one({"id": tier_id}, {"_id": 0})
    if not tier:
        raise HTTPException(status_code=404, detail="Tier not found")
    
    update_data = tier_update.model_dump(exclude_unset=True)
    if update_data:
        await db.subscription_tiers.update_one({"id": tier_id}, {"$set": update_data})
    
    updated = await db.subscription_tiers.find_one({"id": tier_id}, {"_id": 0})
    return updated

@api_router.delete("/subscription-tiers/{tier_id}")
async def delete_subscription_tier(tier_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only super admins can manage tiers")
    
    tier = await db.subscription_tiers.find_one({"id": tier_id}, {"_id": 0})
    if not tier:
        raise HTTPException(status_code=404, detail="Tier not found")
    
    # Check if any tenants are using this tier
    tenant_count = await db.tenants.count_documents({"subscription_tier_id": tier_id})
    if tenant_count > 0:
        raise HTTPException(status_code=400, detail=f"Cannot delete tier: {tenant_count} tenant(s) are using it")
    
    await db.subscription_tiers.delete_one({"id": tier_id})
    return {"message": "Tier deleted"}

@api_router.patch("/tenants/{tenant_id}/subscription")
async def update_tenant_subscription(tenant_id: str, tier_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only super admins can change subscriptions")
    
    tenant = await db.tenants.find_one({"id": tenant_id}, {"_id": 0})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    
    tier = await db.subscription_tiers.find_one({"id": tier_id}, {"_id": 0})
    if not tier:
        raise HTTPException(status_code=404, detail="Tier not found")
    
    # Update tenant subscription and sync enabled features
    await db.tenants.update_one(
        {"id": tenant_id},
        {"$set": {
            "subscription_tier_id": tier_id,
            "subscription_started_at": datetime.now(timezone.utc).isoformat(),
            "enabled_features": tier["allowed_features"]
        }}
    )
    
    mailer.run_in_background(notifications.notify_subscription_changed(db, tenant_id, tier_id))
    updated = await db.tenants.find_one({"id": tenant_id}, {"_id": 0})
    return Tenant(**updated)

@api_router.get("/tenants/{tenant_id}/overview")
async def get_tenant_overview(tenant_id: str, current_user: User = Depends(get_current_user)):
    """Super-admin only: a snapshot of everything inside one tenant (people, assets, setup data)."""
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Access denied")
    tenant = await db.tenants.find_one({"id": tenant_id}, {"_id": 0})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    tq = {"tenant_id": tenant_id}

    users = await db.users.find(tq, {"_id": 0, "password_hash": 0}).to_list(500)
    last_login: dict = {}
    async for a in db.audit_log.find({**tq, "action": "login"}, {"_id": 0, "user_id": 1, "timestamp": 1}).sort("timestamp", -1).limit(2000):
        last_login.setdefault(a.get("user_id"), a.get("timestamp"))
    user_rows = [{
        "name": u.get("name"), "email": u.get("email"), "role": u.get("role"),
        "status": u.get("status", "active"), "last_login": last_login.get(u.get("id")),
        "created_at": u.get("created_at"),
    } for u in users]

    status_counts: dict = {}
    async for a in db.assets.find(tq, {"_id": 0, "status": 1}):
        st = a.get("status") or "unknown"
        status_counts[st] = status_counts.get(st, 0) + 1

    async def names(coll: str, field: str = "name") -> list:
        return [d.get(field) async for d in db[coll].find(tq, {"_id": 0, field: 1}).limit(200)]

    counts = {}
    for key, coll in [("assets", "assets"), ("users", "users"), ("departments", "departments"), ("locations", "locations"),
                      ("vendors", "vendors"), ("licenses", "licenses"), ("products", "products"), ("groups", "groups"),
                      ("tickets", "tickets"), ("orders", "orders")]:
        counts[key] = await db[coll].count_documents(tq)
    counts["open_tickets"] = await db.tickets.count_documents({**tq, "status": TicketStatus.OPEN})

    tier = await db.subscription_tiers.find_one({"id": tenant.get("subscription_tier_id") or "tier-free"}, {"_id": 0, "name": 1})
    return {
        "tenant": {k: tenant.get(k) for k in ("id", "name", "domain", "subdomain", "status", "created_at", "subscription_started_at")},
        "tier": (tier or {}).get("name"),
        "counts": counts,
        "assets_by_status": status_counts,
        "users": user_rows,
        "departments": await names("departments"),
        "locations": await names("locations"),
        "vendors": await names("vendors"),
        "licenses": await names("licenses"),
    }

@api_router.get("/tenants/{tenant_id}/usage")
async def get_tenant_usage(tenant_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role == UserRole.EMPLOYEE:
        raise HTTPException(status_code=403, detail="Access denied")
    if current_user.role not in [UserRole.SUPER_ADMIN] and current_user.tenant_id != tenant_id:
        raise HTTPException(status_code=403, detail="Access denied")
    
    tenant = await db.tenants.find_one({"id": tenant_id}, {"_id": 0})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    
    # Get current tier
    tier_id = tenant.get("subscription_tier_id") or "tier-free"
    tier = await db.subscription_tiers.find_one({"id": tier_id}, {"_id": 0})
    if not tier:
        # Fallback to default tier
        tier = await db.subscription_tiers.find_one({"is_default": True}, {"_id": 0})
    if not tier:
        tier = {"id": tier_id, "name": "Free", "limits": {}}
    
    # Calculate current usage
    user_count = await db.users.count_documents({"tenant_id": tenant_id})
    asset_count = await db.assets.count_documents({"tenant_id": tenant_id})
    
    # Monthly counts
    month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    order_count = await db.orders.count_documents({
        "tenant_id": tenant_id,
        "created_at": {"$gte": month_start.isoformat()}
    })
    ticket_count = await db.tickets.count_documents({
        "tenant_id": tenant_id,
        "created_at": {"$gte": month_start.isoformat()}
    })
    
    limits = tier.get("limits", {})
    
    usage = {
        "tenant_id": tenant_id,
        "tier": tier,
        "current_usage": {
            "users": user_count,
            "assets": asset_count,
            "orders_this_month": order_count,
            "tickets_this_month": ticket_count,
        },
        "limits": {
            "max_users": limits.get("max_users", 3),
            "max_assets": limits.get("max_assets", 10),
            "max_orders_per_month": limits.get("max_orders_per_month", 5),
            "max_tickets_per_month": limits.get("max_tickets_per_month", 10),
        },
        "subscription_started_at": tenant.get("subscription_started_at"),
    }
    
    return usage

# ── Billing / Invoices ────────────────────────────────────────────────────────

@api_router.get("/invoices")
async def list_invoices(current_user: User = Depends(get_current_user)):
    if current_user.role == UserRole.EMPLOYEE:
        raise HTTPException(status_code=403, detail="Access denied")
    query = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    invoices = await db.invoices.find(query, {"_id": 0}).sort("created_at", -1).to_list(100)
    return invoices

@api_router.post("/invoices")
async def create_invoice(invoice_data: InvoiceCreate, tenant_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only super admins can create invoices")
    invoice = Invoice(tenant_id=tenant_id, **invoice_data.model_dump())
    await db.invoices.insert_one(invoice.model_dump())
    mailer.run_in_background(notifications.notify_invoice(db, invoice.id, "issued"))
    return invoice

@api_router.patch("/invoices/{invoice_id}")
async def update_invoice(invoice_id: str, update: InvoiceUpdate, current_user: User = Depends(get_current_user)):
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only super admins can update invoices")
    invoice = await db.invoices.find_one({"id": invoice_id}, {"_id": 0})
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    update_data = {k: v for k, v in update.model_dump().items() if v is not None}
    if update_data:
        await db.invoices.update_one({"id": invoice_id}, {"$set": update_data})
    return await db.invoices.find_one({"id": invoice_id}, {"_id": 0})

# ── PayU Payment Endpoints ────────────────────────────────────────────────────

def _payu_request_hash(key, txnid, amount, productinfo, firstname, email, salt, udf1='', udf2='', udf3='', udf4='', udf5=''):
    s = f"{key}|{txnid}|{amount}|{productinfo}|{firstname}|{email}|{udf1}|{udf2}|{udf3}|{udf4}|{udf5}||||||{salt}"
    return hashlib.sha512(s.encode('utf-8')).hexdigest()

def _payu_response_hash(salt, status, txnid, amount, productinfo, firstname, email, key, udf1='', udf2='', udf3='', udf4='', udf5=''):
    s = f"{salt}|{status}||||||{udf5}|{udf4}|{udf3}|{udf2}|{udf1}|{email}|{firstname}|{productinfo}|{amount}|{txnid}|{key}"
    return hashlib.sha512(s.encode('utf-8')).hexdigest()

@api_router.post("/payments/initiate")
async def initiate_payment(request: Request, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Only the company admin can change the subscription plan")
    body = await request.json()
    tier_id = body.get('tier_id')
    if not tier_id:
        raise HTTPException(status_code=400, detail="tier_id is required")

    tier = await db.subscription_tiers.find_one({"id": tier_id}, {"_id": 0})
    if not tier:
        raise HTTPException(status_code=404, detail="Tier not found")

    price = tier.get('price_monthly', 0.0)
    if price <= 0:
        raise HTTPException(status_code=400, detail="This plan is free — no payment needed")

    if not PAYU_KEY or not PAYU_SALT:
        raise HTTPException(status_code=503, detail="Payment gateway not configured")

    txnid = str(uuid.uuid4()).replace('-', '')[:20]
    amount = f"{price:.2f}"
    productinfo = f"{tier['name']} Plan"
    name_parts = (current_user.name or current_user.email).split()
    firstname = name_parts[0] if name_parts else current_user.email.split('@')[0]
    email = current_user.email

    now = datetime.now(timezone.utc)
    invoice_id = str(uuid.uuid4())
    invoice_data = {
        "id": invoice_id,
        "tenant_id": current_user.tenant_id,
        "user_id": current_user.id,
        "tier_id": tier_id,
        "tier_name": tier['name'],
        "amount": price,
        "currency": tier.get('currency', 'INR'),
        "status": "pending",
        "txn_id": txnid,
        "payu_txn_id": "",
        "description": f"{tier['name']} Plan - Monthly Subscription",
        "period_start": now.isoformat(),
        "period_end": (now + timedelta(days=30)).isoformat(),
        "paid_at": None,
        "created_at": now.isoformat(),
    }
    await db.invoices.insert_one(invoice_data)

    hash_val = _payu_request_hash(PAYU_KEY, txnid, amount, productinfo, firstname, email, PAYU_SALT, udf1=invoice_id, udf2=current_user.tenant_id)

    return {
        "payu_url": PAYU_URL,
        "params": {
            "key": PAYU_KEY,
            "txnid": txnid,
            "amount": amount,
            "productinfo": productinfo,
            "firstname": firstname,
            "email": email,
            "phone": "",
            "surl": f"{BACKEND_URL}/api/payments/success",
            "furl": f"{BACKEND_URL}/api/payments/failure",
            "hash": hash_val,
            "udf1": invoice_id,
            "udf2": current_user.tenant_id,
            "udf3": "",
            "udf4": "",
            "udf5": "",
        }
    }

@api_router.post("/payments/success")
async def payment_success(request: Request):
    form = await request.form()
    data = dict(form)

    status_val = data.get('status', '')
    txnid = data.get('txnid', '')
    amount = data.get('amount', '')
    productinfo = data.get('productinfo', '')
    firstname = data.get('firstname', '')
    email = data.get('email', '')
    payu_hash = data.get('hash', '')
    udf1 = data.get('udf1', '')   # invoice_id
    udf2 = data.get('udf2', '')   # tenant_id
    mihpayid = data.get('mihpayid', '')

    expected = _payu_response_hash(PAYU_SALT, status_val, txnid, amount, productinfo, firstname, email, PAYU_KEY, udf1=udf1, udf2=udf2)
    if payu_hash != expected:
        return RedirectResponse(f"{FRONTEND_URL}/subscription?payment=tampered", status_code=302)

    if status_val == 'Success':
        await db.invoices.update_one(
            {"id": udf1},
            {"$set": {"status": "paid", "payu_txn_id": mihpayid, "paid_at": datetime.now(timezone.utc).isoformat()}}
        )
        invoice = await db.invoices.find_one({"id": udf1}, {"_id": 0})
        if invoice:
            tier = await db.subscription_tiers.find_one({"id": invoice['tier_id']}, {"_id": 0})
            if tier:
                await db.tenants.update_one(
                    {"id": udf2},
                    {"$set": {
                        "subscription_tier_id": invoice['tier_id'],
                        "subscription_started_at": datetime.now(timezone.utc).isoformat(),
                        "enabled_features": tier.get('allowed_features', [])
                    }}
                )
        mailer.run_in_background(notifications.notify_invoice(db, udf1, "paid"))
        return RedirectResponse(f"{FRONTEND_URL}/subscription?payment=success", status_code=302)
    else:
        await db.invoices.update_one({"id": udf1, "status": {"$ne": "paid"}}, {"$set": {"status": "failed"}})
        mailer.run_in_background(notifications.notify_invoice(db, udf1, "failed"))
        return RedirectResponse(f"{FRONTEND_URL}/subscription?payment=failed", status_code=302)

@api_router.post("/payments/failure")
async def payment_failure(request: Request):
    form = await request.form()
    data = dict(form)
    udf1 = data.get('udf1', '')
    if udf1:
        await db.invoices.update_one({"id": udf1, "status": {"$ne": "paid"}}, {"$set": {"status": "failed"}})
        mailer.run_in_background(notifications.notify_invoice(db, udf1, "failed"))
    return RedirectResponse(f"{FRONTEND_URL}/subscription?payment=failed", status_code=302)

# ── DELETE endpoints ──────────────────────────────────────────────────────────

@api_router.delete("/products/{product_id}")
async def delete_product(product_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    product = await db.products.find_one({"id": product_id}, {"_id": 0})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    if current_user.role != UserRole.SUPER_ADMIN and product.get("tenant_id") != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="You can only delete your organisation's products")
    # Soft delete
    await db.products.update_one({"id": product_id}, {"$set": {"is_deleted": True, "deleted_at": datetime.now(timezone.utc).isoformat()}})
    await write_audit_log(current_user.id, "delete", "product", product_id, tenant_id=current_user.tenant_id)
    return {"message": "Product deleted successfully"}

@api_router.delete("/assets/{asset_id}")
async def delete_asset(asset_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    asset = await db.assets.find_one({"id": asset_id}, {"_id": 0})
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    if current_user.role != UserRole.SUPER_ADMIN and asset.get("tenant_id") != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Access denied")
    # Soft delete
    await db.assets.update_one({"id": asset_id}, {"$set": {"is_deleted": True, "deleted_at": datetime.now(timezone.utc).isoformat()}})
    await write_audit_log(current_user.id, "delete", "asset", asset_id, tenant_id=current_user.tenant_id)
    return {"message": "Asset deleted successfully"}

@api_router.delete("/tickets/{ticket_id}")
async def delete_ticket(ticket_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]:
        raise HTTPException(status_code=403, detail="Access denied")
    ticket = await db.tickets.find_one({"id": ticket_id}, {"_id": 0})
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    _assert_same_tenant(current_user, ticket.get("tenant_id"))
    await db.tickets.delete_one({"id": ticket_id})
    await write_audit_log(current_user.id, "delete", "ticket", ticket_id, tenant_id=current_user.tenant_id)
    return {"message": "Ticket deleted successfully"}

@api_router.delete("/orders/{order_id}")
async def delete_order(order_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    _assert_same_tenant(current_user, order.get("tenant_id"))
    if order.get("status") == OrderStatus.FULFILLED:
        raise HTTPException(status_code=400, detail="Cannot delete a fulfilled order")
    if order.get("status") == OrderStatus.APPROVED:
        await db.products.update_one({"id": order["product_id"]}, {"$inc": {"stock": order.get("quantity", 1)}})
    await db.orders.delete_one({"id": order_id})
    await write_audit_log(current_user.id, "delete", "order", order_id, tenant_id=current_user.tenant_id)
    return {"message": "Order deleted successfully"}

# ── Feature 1: Notifications endpoint ────────────────────────────────────────

async def _zero() -> int:
    """Stand-in for a count that does not apply to this user, so it can sit inside asyncio.gather."""
    return 0

@api_router.get("/notifications")
async def get_notifications(current_user: User = Depends(get_current_user)):
    tenant_id = current_user.tenant_id
    tenant = {"tenant_id": tenant_id} if tenant_id else {}
    is_manager = current_user.role in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]

    # warranty_end_date is stored either as a full ISO datetime or as YYYY-MM-DD. Both begin with the date, so a plain
    # string range does the "next 30 days" test inside the database and no asset has to be loaded to be counted.
    today = datetime.now(timezone.utc).date()
    warranty_from = today.isoformat()
    warranty_to = (today + timedelta(days=31)).isoformat()  # exclusive: the day after the 30-day window

    # All four counts are independent, so they run at the same time instead of one after another.
    pending_count, expiring, overdue, my_tickets = await asyncio.gather(
        db.orders.count_documents({"status": "pending", **tenant}) if is_manager else _zero(),
        db.assets.count_documents({"is_deleted": {"$ne": True}, **tenant,
                                   "warranty_end_date": {"$gte": warranty_from, "$lt": warranty_to}}) if is_manager else _zero(),
        # tenant-wide, so admins/managers only
        db.maintenance_schedules.count_documents({"status": "overdue", **tenant}) if is_manager else _zero(),
        db.tickets.count_documents({"assigned_to": current_user.id, "status": {"$in": ["open", "in_progress"]}})
        if current_user.role in [UserRole.HELPDESK_AGENT, UserRole.ASSET_MANAGER] else _zero(),
    )

    notifications = []
    if pending_count > 0:
        notifications.append({
            "type": "pending_order",
            "message": f"{pending_count} order{'s' if pending_count > 1 else ''} awaiting approval",
            "count": pending_count,
            "link": "/orders"
        })
    if expiring > 0:
        notifications.append({
            "type": "expiring_warranty",
            "message": f"{expiring} warranty{'s' if expiring > 1 else ''} expiring within 30 days",
            "count": expiring,
            "link": "/assets"
        })
    if overdue > 0:
        notifications.append({
            "type": "overdue_maintenance",
            "message": f"{overdue} maintenance task{'s' if overdue > 1 else ''} overdue",
            "count": overdue,
            "link": "/assets"
        })
    if my_tickets > 0:
        notifications.append({
            "type": "assigned_ticket",
            "message": f"{my_tickets} ticket{'s' if my_tickets > 1 else ''} assigned to you",
            "count": my_tickets,
            "link": "/tickets"
        })
    return notifications

# ── Feature 1: Email alerts trigger ──────────────────────────────────────────

@api_router.post("/alerts/trigger")
async def trigger_email_alerts(current_user: User = Depends(get_current_user)):
    """Manually trigger alert emails to all tenant admins."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")

    tenant_id = current_user.tenant_id
    sent_count = 0

    # Find admin emails to notify
    admin_query = {"role": {"$in": ["tenant_admin", "super_admin"]}}
    if tenant_id:
        admin_query["tenant_id"] = tenant_id
    admins = await db.users.find(admin_query, {"_id": 0, "email": 1, "name": 1}).to_list(100)
    admin_emails = [a["email"] for a in admins if a.get("email")]

    # Check expiring warranties
    asset_query = {"is_deleted": {"$ne": True}}
    if tenant_id:
        asset_query["tenant_id"] = tenant_id
    assets = await db.assets.find(asset_query, {"_id": 0, "photo_url": 0}).to_list(1000)
    now = datetime.now(timezone.utc)
    today = now.date()
    threshold = today + timedelta(days=30)
    expiring_assets = [
        f"{a.get('asset_tag', 'Unknown')} — warranty ends {a['warranty_end_date'][:10]}"
        for a in assets
        if (end := _to_date(a.get("warranty_end_date"))) and today <= end <= threshold
    ]
    if expiring_assets:
        for email in admin_emails:
            await send_alert_email(
                email,
                f"⚠️ {len(expiring_assets)} Warranty Expiring Soon",
                expiring_assets,
                "The following assets have warranties expiring within 30 days:"
            )
        sent_count += len(admin_emails)

    # Check overdue maintenance (use correct collection name)
    maint_query = {"status": {"$in": ["scheduled", "overdue", "in_progress"]}}
    if tenant_id:
        maint_query["tenant_id"] = tenant_id
    schedules = await db.maintenance_schedules.find(maint_query, {"_id": 0}).to_list(500)
    now_date = now.date().isoformat()
    overdue_maint = [
        f"{s.get('title', 'Untitled')} — was due {s['scheduled_date'][:10]}"
        for s in schedules
        if s.get("scheduled_date") and s["scheduled_date"][:10] < now_date
    ]
    if overdue_maint:
        for email in admin_emails:
            await send_alert_email(
                email,
                f"🔧 {len(overdue_maint)} Maintenance Tasks Overdue",
                overdue_maint,
                "The following maintenance tasks are past their scheduled date:"
            )
        sent_count += len(admin_emails)

    # Check pending orders
    order_query = {"status": "pending"}
    if tenant_id:
        order_query["tenant_id"] = tenant_id
    pending_orders = await db.orders.find(order_query, {"_id": 0}).to_list(100)
    if pending_orders:
        items = [f"Order ID: {o['id'][:8]}... — Qty: {o.get('quantity', 1)}" for o in pending_orders]
        for email in admin_emails:
            await send_alert_email(
                email,
                f"📦 {len(pending_orders)} Orders Awaiting Approval",
                items,
                "The following orders are waiting for your approval:"
            )
        sent_count += len(admin_emails)

    await write_audit_log(current_user.id, "trigger_alerts", "system", "alerts", f"Sent to {sent_count} recipients", tenant_id=current_user.tenant_id)
    return {"message": f"Alert emails sent to {len(admin_emails)} admin(s)", "alerts_triggered": sent_count}

async def _get_asset_for_user(asset_id: str, user: User) -> dict:
    """Load an asset the caller may access: super admin any, everyone else only their own tenant's (else 404)."""
    asset = await db.assets.find_one({"id": asset_id}, {"_id": 0})
    if not asset or (user.role != UserRole.SUPER_ADMIN and asset.get("tenant_id") != user.tenant_id):
        raise HTTPException(status_code=404, detail="Asset not found")
    return asset

# ── Feature 3: Asset History endpoint ────────────────────────────────────────

@api_router.get("/assets/{asset_id}/history")
async def get_asset_history(asset_id: str, current_user: User = Depends(get_current_user)):
    await _get_asset_for_user(asset_id, current_user)

    history = await db.asset_history.find(
        {"asset_id": asset_id}, {"_id": 0}
    ).sort("date", -1).to_list(200)

    # Enrich with user names
    user_ids = list({h["performed_by"] for h in history if h.get("performed_by")})
    users = await db.users.find({"id": {"$in": user_ids}}, {"_id": 0, "id": 1, "name": 1, "email": 1}).to_list(100)
    user_map = {u["id"]: u for u in users}

    for h in history:
        uid = h.get("performed_by")
        h["performed_by_name"] = user_map.get(uid, {}).get("name", "Unknown")

    # Fill holder names for entries written before names were stored
    holder_ids = [h.get(k) for h in history for k in ("from_user_id", "to_user_id")]
    holder_names = await _user_names(holder_ids)
    for h in history:
        if h.get("from_user_id") and not h.get("from_user_name"):
            h["from_user_name"] = holder_names.get(h["from_user_id"])
        if h.get("to_user_id") and not h.get("to_user_name"):
            h["to_user_name"] = holder_names.get(h["to_user_id"])

    return history

def _holder_periods(entries: List[dict], uid: Optional[str] = None) -> List[dict]:
    """Fold oldest-first history entries into holding periods.

    With `uid`, only that user's periods are returned; otherwise every holder's. A period is
    {user_id, user_name, from, to, action, ended_by}; `to` is None while still held.
    """
    open_periods: Dict[str, dict] = {}
    periods: List[dict] = []
    for e in entries:
        frm, to = e.get("from_user_id"), e.get("to_user_id")
        if frm and (uid is None or frm == uid):
            p = open_periods.pop(frm, None)
            if p is None:  # start predates holder tracking
                p = {"user_id": frm, "user_name": e.get("from_user_name"), "from": None, "action": None}
            p.update({"to": e["date"], "ended_by": e["action"]})
            periods.append(p)
        if to and (uid is None or to == uid):
            open_periods[to] = {"user_id": to, "user_name": e.get("to_user_name"), "from": e["date"],
                                "to": None, "action": e["action"], "ended_by": None}
    return periods + list(open_periods.values())

@api_router.get("/assets/{asset_id}/assignment-history")
async def get_asset_assignment_history(asset_id: str, current_user: User = Depends(get_current_user)):
    """Every person who has held this asset, newest first, with from/to dates."""
    await _get_asset_for_user(asset_id, current_user)
    entries = await db.asset_history.find(
        {"asset_id": asset_id, "$or": [{"to_user_id": {"$ne": None}}, {"from_user_id": {"$ne": None}}]},
        {"_id": 0},
    ).sort("date", 1).to_list(500)
    periods = _holder_periods(entries)
    names = await _user_names([p["user_id"] for p in periods])
    for p in periods:
        p["user_name"] = names.get(p["user_id"]) or p.get("user_name") or "Unknown"
    periods.sort(key=lambda p: p["from"] or "", reverse=True)
    return periods

async def _scoped_employee(user_id: str, current_user: User) -> dict:
    """Load an employee the caller may view: managers within their tenant, anyone else only themself."""
    privileged = [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]
    if current_user.role not in privileged and current_user.id != user_id:
        raise HTTPException(status_code=403, detail="Access denied")
    target = await db.users.find_one({"id": user_id}, {"_id": 0, "password_hash": 0})
    if not target or (current_user.role != UserRole.SUPER_ADMIN and target.get("tenant_id") != current_user.tenant_id):
        raise HTTPException(status_code=404, detail="User not found")
    return target

def _held_query(uid: str) -> dict:
    """Mongo filter for assets an employee currently holds (assigned or checked out)."""
    return {
        "is_deleted": {"$ne": True},
        "$or": [
            {"assigned_to": uid, "status": {"$in": ["assigned", "in_use", "under_maintenance"]}},
            {"checked_out_to": uid, "status": "checked_out"},
        ],
    }

_LEGACY_HOLDER_NOTE = re.compile(r"^(Assigned to|Checked out to) ([0-9a-f-]{36})(.*)$")

@api_router.post("/assets/history/backfill")
async def backfill_history_holders(current_user: User = Depends(get_current_user)):
    """Idempotently add holder names/ids to history entries written before holder tracking.

    Recovers the new holder from the old "Assigned to <id>" / "Checked out to <id>" notes and
    derives the previous holder by replaying each asset's entries in order.
    """
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    asset_query = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    asset_ids = [a["id"] async for a in db.assets.find(asset_query, {"_id": 0, "id": 1})]

    updated = 0
    for i in range(0, len(asset_ids), 200):
        chunk = asset_ids[i:i + 200]
        entries = await db.asset_history.find({"asset_id": {"$in": chunk}}, {"_id": 0}).sort("date", 1).to_list(None)
        by_asset: Dict[str, List[dict]] = {}
        for e in entries:
            by_asset.setdefault(e["asset_id"], []).append(e)
        names = await _user_names([
            m.group(2) for e in entries if (m := _LEGACY_HOLDER_NOTE.match(e.get("notes", "")))
        ] + [e.get(k) for e in entries for k in ("from_user_id", "to_user_id")])

        for es in by_asset.values():
            holder: Optional[str] = None
            for e in es:
                changes: dict = {}
                m = _LEGACY_HOLDER_NOTE.match(e.get("notes", ""))
                if "to_user_id" not in e and m and e["action"] in ("assigned", "checked_out"):
                    to_id = m.group(2)
                    changes["to_user_id"] = to_id
                    changes["to_user_name"] = names.get(to_id)
                    if holder:
                        changes["from_user_id"], changes["from_user_name"] = holder, names.get(holder)
                    if names.get(to_id):
                        changes["notes"] = f"{m.group(1)} {names[to_id]}{m.group(3)}"
                elif "from_user_id" not in e and e["action"] in ("returned", "retrieved") and holder:
                    changes["from_user_id"], changes["from_user_name"] = holder, names.get(holder)
                if changes:
                    await db.asset_history.update_one({"id": e["id"]}, {"$set": changes})
                    updated += 1
                    e.update(changes)
                if e.get("to_user_id"):
                    holder = e["to_user_id"]
                elif e["action"] in ("returned", "retrieved"):
                    holder = None
    return {"updated": updated}

@api_router.get("/users/assets-summary")
async def get_users_assets_summary(current_user: User = Depends(get_current_user)):
    """Map of user id -> number of assets currently held, for the employee list."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]:
        raise HTTPException(status_code=403, detail="Access denied")
    base = {"is_deleted": {"$ne": True}}
    if current_user.role != UserRole.SUPER_ADMIN:
        base["tenant_id"] = current_user.tenant_id
    counts: Dict[str, int] = {}
    async for a in db.assets.find(
        {**base, "status": {"$in": ["assigned", "in_use", "under_maintenance", "checked_out"]}},
        {"_id": 0, "assigned_to": 1, "checked_out_to": 1, "status": 1},
    ):
        holder = a.get("checked_out_to") if a["status"] == "checked_out" else a.get("assigned_to")
        if holder:
            counts[holder] = counts.get(holder, 0) + 1
    return counts

@api_router.get("/users/{user_id}/assets")
async def get_user_assets(user_id: str, current_user: User = Depends(get_current_user)):
    """Assets an employee holds now, plus the ones they held before."""
    target = await _scoped_employee(user_id, current_user)
    tenant_filter = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    asset_fields = {"_id": 0, "id": 1, "asset_tag": 1, "serial_number": 1, "status": 1, "product_id": 1,
                    "assigned_date": 1, "checkout_date": 1, "expected_return_date": 1, "location": 1}

    current = await db.assets.find({**tenant_filter, **_held_query(user_id)}, asset_fields).to_list(500)

    entries = await db.asset_history.find(
        {"$or": [{"to_user_id": user_id}, {"from_user_id": user_id}]}, {"_id": 0}
    ).sort("date", 1).to_list(2000)
    by_asset: Dict[str, List[dict]] = {}
    for e in entries:
        by_asset.setdefault(e["asset_id"], []).append(e)

    past_rows: List[dict] = []
    for aid, es in by_asset.items():
        for p in _holder_periods(es, uid=user_id):
            if p["to"] is not None:
                past_rows.append({**p, "asset_id": aid})
    past_asset_ids = list({r["asset_id"] for r in past_rows} | {a["id"] for a in current})
    meta = {a["id"]: a for a in await db.assets.find(
        {**tenant_filter, "id": {"$in": past_asset_ids}}, asset_fields).to_list(len(past_asset_ids) or 1)}

    product_ids = list({a.get("product_id") for a in meta.values() if a.get("product_id")})
    products = {p["id"]: p.get("name", "") for p in await db.products.find(
        {"id": {"$in": product_ids}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(product_ids) or 1)}

    def shape(a: dict) -> dict:
        return {**a, "product_name": products.get(a.get("product_id"), "")}

    past = [
        {"asset": shape(meta[r["asset_id"]]), "assigned_on": r["from"], "released_on": r["to"],
         "ended_by": r["ended_by"]}
        for r in past_rows if r["asset_id"] in meta
    ]
    past.sort(key=lambda r: r["released_on"] or "", reverse=True)
    return {
        "user": {"id": target["id"], "name": target.get("name"), "email": target.get("email"),
                 "employee_id": target.get("employee_id")},
        "current": [shape(a) for a in current],
        "past": past,
    }

# ── Feature 5: Department endpoints ──────────────────────────────────────────

@api_router.post("/departments", response_model=Department)
async def create_department(dept_data: DepartmentCreate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    if current_user.role == UserRole.TENANT_ADMIN and dept_data.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Cannot create departments for other tenants")
    if current_user.role == UserRole.SUPER_ADMIN:
        await _validate_tenant_ref(dept_data.tenant_id)
    dept = Department(**dept_data.model_dump())
    await db.departments.insert_one(dept.model_dump())
    return dept

@api_router.get("/departments")
async def get_departments(current_user: User = Depends(get_current_user)):
    query: dict = {}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id
    depts = await db.departments.find(query, {"_id": 0}).to_list(500)
    out = [Department(**d).model_dump() for d in depts]
    if current_user.role == UserRole.SUPER_ADMIN:
        names = {t["id"]: t.get("name") async for t in db.tenants.find({}, {"_id": 0, "id": 1, "name": 1})}
        for d in out:
            d["tenant_name"] = names.get(d.get("tenant_id")) or "—"
    return out

@api_router.patch("/departments/{dept_id}", response_model=Department)
async def update_department(dept_id: str, update: DepartmentUpdate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    dept = await db.departments.find_one({"id": dept_id}, {"_id": 0})
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    if current_user.role == UserRole.TENANT_ADMIN and dept["tenant_id"] != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Access denied")
    update_data = update.model_dump(exclude_unset=True)
    await db.departments.update_one({"id": dept_id}, {"$set": update_data})
    updated = await db.departments.find_one({"id": dept_id}, {"_id": 0})
    return Department(**updated)

@api_router.delete("/departments/{dept_id}")
async def delete_department(dept_id: str, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    dept = await db.departments.find_one({"id": dept_id}, {"_id": 0})
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    _assert_same_tenant(current_user, dept.get("tenant_id"))
    # Assets/users that pointed at this department become "No Department" instead of silently disappearing from reports
    a = await db.assets.update_many({"department_id": dept_id}, {"$set": {"department_id": None}})
    u = await db.users.update_many({"department_id": dept_id}, {"$set": {"department_id": None}})
    await db.departments.delete_one({"id": dept_id})
    return {"message": f"Department deleted. {a.modified_count} asset(s) and {u.modified_count} user(s) are now unassigned."}

@api_router.get("/departments/{dept_id}/stats")
async def get_department_stats(dept_id: str, current_user: User = Depends(get_current_user)):
    dept = await db.departments.find_one({"id": dept_id}, {"_id": 0})
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    _assert_same_tenant(current_user, dept.get("tenant_id"))
    asset_count = await db.assets.count_documents({"department_id": dept_id, "is_deleted": {"$ne": True}})
    user_count = await db.users.count_documents({"department_id": dept_id})
    assets = await db.assets.find({"department_id": dept_id, "is_deleted": {"$ne": True}}, {"_id": 0, "purchase_price": 1}).to_list(5000)
    total_value = sum(a.get("purchase_price", 0) for a in assets)
    return {
        "department_id": dept_id,
        "name": dept["name"],
        "asset_count": asset_count,
        "user_count": user_count,
        "total_asset_value": round(total_value, 2),
        "budget": dept.get("budget", 0)
    }

# ── Bulk operations ───────────────────────────────────────────────────────────

class BulkDeleteRequest(BaseModel):
    ids: List[str]

@api_router.post("/assets/bulk-delete")
async def bulk_delete_assets(body: BulkDeleteRequest, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    if not body.ids:
        raise HTTPException(status_code=400, detail="No asset IDs provided")

    query: dict = {"id": {"$in": body.ids}}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id

    result = await db.assets.update_many(
        query,
        {"$set": {"is_deleted": True, "deleted_at": datetime.now(timezone.utc).isoformat()}}
    )
    await write_audit_log(current_user.id, "bulk_delete", "assets", ",".join(body.ids), f"{result.modified_count} assets deleted", tenant_id=current_user.tenant_id)
    return {"message": f"{result.modified_count} assets deleted successfully"}

@api_router.post("/tickets/bulk-delete")
async def bulk_delete_tickets(body: BulkDeleteRequest, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]:
        raise HTTPException(status_code=403, detail="Access denied")
    if not body.ids:
        raise HTTPException(status_code=400, detail="No ticket IDs provided")

    query: dict = {"id": {"$in": body.ids}}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id

    result = await db.tickets.delete_many(query)
    return {"message": f"{result.deleted_count} tickets deleted successfully"}

# ── CSV Export endpoints ───────────────────────────────────────────────────────

@api_router.get("/assets/export/csv")
async def export_assets_csv(current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")

    query: dict = {"is_deleted": {"$ne": True}}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id

    assets = await db.assets.find(query, {"_id": 0, "photo_url": 0}).to_list(10000)

    import io, csv as csv_module
    output = io.StringIO()
    fieldnames = ["id", "name", "asset_tag", "serial_number", "category", "status",
                  "assigned_to", "previous_owner", "grade", "purchase_price", "purchase_date",
                  "warranty_end_date", "location", "description", "remarks"]
    writer = csv_module.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for asset in assets:
        writer.writerow(asset)

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=assets_export.csv"}
    )

@api_router.get("/orders/export/csv")
async def export_orders_csv(current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")

    query: dict = {}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id

    orders = await db.orders.find(query, {"_id": 0}).to_list(10000)

    import io, csv as csv_module
    output = io.StringIO()
    fieldnames = ["id", "user_id", "product_id", "quantity", "status", "approved_by", "approval_date", "created_at"]
    writer = csv_module.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for order in orders:
        writer.writerow(order)

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=orders_export.csv"}
    )

# ── Audit log endpoint ────────────────────────────────────────────────────────

async def _tenant_audit_scope(tenant_id: Optional[str]) -> dict:
    """Audit query for a tenant user: only their tenant's rows, never actions performed by super admins."""
    super_ids = [u["id"] async for u in db.users.find({"role": UserRole.SUPER_ADMIN.value}, {"_id": 0, "id": 1})]
    scope: dict = {"tenant_id": tenant_id}
    if super_ids:
        scope["user_id"] = {"$nin": super_ids}
    return scope

@api_router.get("/audit-log")
async def get_audit_log(
    current_user: User = Depends(get_current_user),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200)
):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    skip = (page - 1) * limit
    query: dict = {} if current_user.role == UserRole.SUPER_ADMIN else await _tenant_audit_scope(current_user.tenant_id)
    logs = await db.audit_log.find(query, {"_id": 0}).sort("timestamp", -1).skip(skip).limit(limit).to_list(limit)
    return logs

# ═══════════════════════════════════════════════════════════════════════════
# USER PROFILE & PASSWORD CHANGE
# ═══════════════════════════════════════════════════════════════════════════

@api_router.get("/profile")
async def get_profile(current_user: User = Depends(get_current_user_hybrid)):
    """Return current user profile with assigned assets, open tickets, recent orders."""
    user_doc = await db.users.find_one({"id": current_user.id}, {"_id": 0, "password_hash": 0})
    assets = await db.assets.find({"assigned_to": current_user.id, "is_deleted": {"$ne": True}}, {"_id": 0, "photo_url": 0}).to_list(100)
    tickets = await db.tickets.find({"created_by": current_user.id, "status": {"$in": ["open", "in_progress"]}}, {"_id": 0}).sort("created_at", -1).to_list(20)
    orders = await db.orders.find({"user_id": current_user.id}, {"_id": 0}).sort("created_at", -1).to_list(20)
    return {
        "user": user_doc,
        "assigned_assets": assets,
        "open_tickets": tickets,
        "recent_orders": orders,
    }

@api_router.put("/profile")
async def update_profile(update: ProfileUpdate, current_user: User = Depends(get_current_user_hybrid)):
    updates = {k: v for k, v in update.model_dump().items() if v is not None}
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    await db.users.update_one({"id": current_user.id}, {"$set": updates})
    invalidate_user_cache(current_user.id)
    return {"message": "Profile updated"}

@api_router.put("/auth/change-password")
async def change_password(req: ChangePasswordRequest, current_user: User = Depends(get_current_user_hybrid)):
    user_doc = await db.users.find_one({"id": current_user.id})
    if not user_doc:
        raise HTTPException(status_code=404, detail="User not found")
    if not verify_password(req.current_password, user_doc.get("password_hash", "")):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    validate_password_strength(req.new_password)
    new_hash = hash_password(req.new_password)
    await db.users.update_one({"id": current_user.id}, {"$set": {"password_hash": new_hash}})
    invalidate_user_cache(current_user.id)
    await write_audit_log(current_user.id, "change_password", "user", current_user.id, tenant_id=current_user.tenant_id)
    return {"message": "Password changed successfully"}

# ═══════════════════════════════════════════════════════════════════════════
# LOCATION MASTER
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/locations")
async def create_location(loc: LocationCreate, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    data = loc.model_dump()
    if current_user.role != UserRole.SUPER_ADMIN:
        data["tenant_id"] = current_user.tenant_id
    else:
        await _validate_tenant_ref(data.get("tenant_id"))
    location = Location(**data)
    await db.locations.insert_one(location.model_dump())
    return location

@api_router.get("/locations")
async def list_locations(current_user: User = Depends(get_current_user_hybrid)):
    query = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    locs = await db.locations.find(query, {"_id": 0}).sort("name", 1).to_list(1000)
    return locs

@api_router.put("/locations/{location_id}")
async def update_location(location_id: str, update: LocationUpdate, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    updates = {k: v for k, v in update.model_dump().items() if v is not None}
    result = await db.locations.update_one({"id": location_id, **_tenant_scope(current_user)}, {"$set": updates})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Location not found")
    return {"message": "Location updated"}

@api_router.delete("/locations/{location_id}")
async def delete_location(location_id: str, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    result = await db.locations.delete_one({"id": location_id, **_tenant_scope(current_user)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Location not found")
    return {"message": "Location deleted"}

# ═══════════════════════════════════════════════════════════════════════════
# MASTER QR (one QR code for a group of assets, e.g. everything in a room)
# ═══════════════════════════════════════════════════════════════════════════

MASTER_QR_VIEW_ROLES = [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]
MASTER_QR_MANAGE_ROLES = [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]

class MasterQRCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    location: str = Field("", max_length=200)
    asset_ids: List[str] = Field(..., min_length=1, max_length=500)
    is_public: bool = True

class MasterQRUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    location: Optional[str] = Field(None, max_length=200)
    asset_ids: Optional[List[str]] = Field(None, max_length=500)
    is_public: Optional[bool] = None

def _master_qr_scope(current_user: User) -> dict:
    return {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}

async def _live_assets_for(asset_ids: List[str], scope: dict) -> List[dict]:
    """Fetch non-deleted assets (tenant scoped) in the order of asset_ids, with product names attached."""
    assets = await db.assets.find({"id": {"$in": asset_ids}, "is_deleted": {"$ne": True}, **scope}, {"_id": 0}).to_list(len(asset_ids) or 1)
    product_ids = list({a.get("product_id") for a in assets if a.get("product_id")})
    products = await db.products.find({"id": {"$in": product_ids}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(product_ids) or 1)
    names = {p["id"]: p.get("name", "") for p in products}
    order = {aid: i for i, aid in enumerate(asset_ids)}
    for a in assets:
        a["product_name"] = names.get(a.get("product_id"), "")
    assets.sort(key=lambda a: order.get(a["id"], 0))
    return assets

@api_router.post("/master-qrs")
async def create_master_qr(body: MasterQRCreate, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in MASTER_QR_MANAGE_ROLES:
        raise HTTPException(status_code=403, detail="Access denied")
    ids = list(dict.fromkeys(body.asset_ids))
    assets = await _live_assets_for(ids, _master_qr_scope(current_user))
    if len(assets) != len(ids):
        raise HTTPException(status_code=404, detail="Some selected assets were not found")
    tenant_id = current_user.tenant_id or assets[0].get("tenant_id")
    if any(a.get("tenant_id") != tenant_id for a in assets):
        raise HTTPException(status_code=400, detail="Assets must all belong to the same organization")
    doc = {
        "id": str(uuid.uuid4()),
        "name": body.name.strip(),
        "location": body.location.strip(),
        "asset_ids": ids,
        "is_public": body.is_public,
        "tenant_id": tenant_id,
        "created_by": current_user.id,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.master_qrs.insert_one(dict(doc))
    await write_audit_log(current_user.id, "create", "master_qr", doc["id"], f"{doc['name']} ({len(ids)} assets)", tenant_id=tenant_id)
    return {**doc, "asset_count": len(ids)}

@api_router.get("/master-qrs")
async def list_master_qrs(current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in MASTER_QR_VIEW_ROLES:
        raise HTTPException(status_code=403, detail="Access denied")
    docs = await db.master_qrs.find(_master_qr_scope(current_user), {"_id": 0}).sort("created_at", -1).to_list(1000)
    for d in docs:
        d["asset_count"] = len(d.get("asset_ids", []))
        d["is_public"] = d.get("is_public", True)
    return docs

_public_qr_hits: dict = {}  # {ip: [timestamp, ...]}
PUBLIC_QR_MAX_PER_MINUTE = 60

def _rate_limit_public_qr(request: Request) -> None:
    """Per-IP limit shared by the no-login QR endpoints; raises 429 when exceeded."""
    ip = get_client_ip(request)
    now = datetime.now(timezone.utc).timestamp()
    hits = [t for t in _public_qr_hits.get(ip, []) if now - t < 60]
    if len(hits) >= PUBLIC_QR_MAX_PER_MINUTE:
        raise HTTPException(status_code=429, detail="Too many requests. Please try again in a minute.")
    hits.append(now)
    _public_qr_hits[ip] = hits

def _display_org_name(name: str) -> str:
    """Brand casing for display: wherever a name contains iValue/I Value/ivalue it reads "IValue".
    Names without it (other tenants) are returned untouched."""
    return re.sub(r"(?<![A-Za-z])i\s?value", "IValue", name or "", flags=re.IGNORECASE)

@api_router.get("/public/assets/{asset_id}")
async def get_public_asset(asset_id: str, request: Request):
    """No-login view of one asset, reached by scanning its QR code. Non-sensitive fields only:
    no price, no documents; the current holder's name is shown. The unguessable asset id gates access."""
    _rate_limit_public_qr(request)
    assets = await _live_assets_for([asset_id], {})
    if not assets:
        raise HTTPException(status_code=404, detail="This QR code is not available")
    a = assets[0]
    tenant = await db.tenants.find_one({"id": a.get("tenant_id")}, {"_id": 0, "name": 1})
    category = None
    if a.get("product_id"):
        product = await db.products.find_one({"id": a["product_id"]}, {"_id": 0, "category": 1})
        category = (product or {}).get("category")
    department = None
    if a.get("department_id"):
        dept = await db.departments.find_one({"id": a["department_id"]}, {"_id": 0, "name": 1})
        department = (dept or {}).get("name")
    holder_id = await _holder_of(a) if a.get("status") in ("assigned", "in_use", "under_maintenance", "checked_out") else None
    holder = None
    if holder_id:
        holder_user = await db.users.find_one({"id": holder_id}, {"_id": 0, "name": 1})
        holder = (holder_user or {}).get("name")
    return {
        "organization": _display_org_name((tenant or {}).get("name", "")),
        "assigned_to": holder or "",
        "assigned_label": "Checked out to" if a.get("status") == "checked_out" else "Assigned to",
        "asset_tag": a.get("asset_tag", ""),
        "product_name": a.get("product_name", ""),
        "category": category or "",
        "serial_number": a.get("serial_number", ""),
        "status": a.get("status", ""),
        "location": a.get("location", ""),
        "department": department or "",
        "purchase_date": a.get("purchase_date"),
        "warranty_end_date": a.get("warranty_end_date"),
    }

@api_router.get("/public/master-qrs/{master_id}")
async def get_public_master_qr(master_id: str, request: Request):
    """No-login view of a master QR. Only non-sensitive fields; 404 unless the owner left it public."""
    _rate_limit_public_qr(request)

    doc = await db.master_qrs.find_one({"id": master_id}, {"_id": 0})
    if not doc or not doc.get("is_public", True):
        raise HTTPException(status_code=404, detail="This QR code is not available")
    assets = await _live_assets_for(doc.get("asset_ids", []), {"tenant_id": doc["tenant_id"]})
    tenant = await db.tenants.find_one({"id": doc["tenant_id"]}, {"_id": 0, "name": 1})
    return {
        "name": doc["name"],
        "location": doc.get("location", ""),
        "organization": _display_org_name((tenant or {}).get("name", "")),
        "asset_count": len(assets),
        "assets": [
            {
                "asset_tag": a.get("asset_tag", ""),
                "product_name": a.get("product_name", ""),
                "status": a.get("status", ""),
                "location": a.get("location", ""),
            }
            for a in assets
        ],
    }

@api_router.get("/master-qrs/{master_id}")
async def get_master_qr(master_id: str, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in MASTER_QR_VIEW_ROLES:
        raise HTTPException(status_code=403, detail="Access denied")
    scope = _master_qr_scope(current_user)
    doc = await db.master_qrs.find_one({"id": master_id, **scope}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Master QR not found")
    doc["assets"] = await _live_assets_for(doc.get("asset_ids", []), scope)
    doc["asset_count"] = len(doc["assets"])
    doc["is_public"] = doc.get("is_public", True)
    return doc

@api_router.put("/master-qrs/{master_id}")
async def update_master_qr(master_id: str, body: MasterQRUpdate, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in MASTER_QR_MANAGE_ROLES:
        raise HTTPException(status_code=403, detail="Access denied")
    scope = _master_qr_scope(current_user)
    doc = await db.master_qrs.find_one({"id": master_id, **scope}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Master QR not found")
    updates: dict = {}
    if body.name is not None:
        updates["name"] = body.name.strip()
    if body.location is not None:
        updates["location"] = body.location.strip()
    if body.is_public is not None:
        updates["is_public"] = body.is_public
    if body.asset_ids is not None:
        ids = list(dict.fromkeys(body.asset_ids))
        if not ids:
            raise HTTPException(status_code=400, detail="A master QR needs at least one asset")
        assets = await _live_assets_for(ids, {"tenant_id": doc["tenant_id"]})
        if len(assets) != len(ids):
            raise HTTPException(status_code=404, detail="Some assets were not found")
        updates["asset_ids"] = ids
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    await db.master_qrs.update_one({"id": master_id, **scope}, {"$set": updates})
    await write_audit_log(current_user.id, "update", "master_qr", master_id, tenant_id=doc["tenant_id"])
    return {"message": "Master QR updated"}

@api_router.delete("/master-qrs/{master_id}")
async def delete_master_qr(master_id: str, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in MASTER_QR_MANAGE_ROLES:
        raise HTTPException(status_code=403, detail="Access denied")
    result = await db.master_qrs.delete_one({"id": master_id, **_master_qr_scope(current_user)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Master QR not found")
    await write_audit_log(current_user.id, "delete", "master_qr", master_id, tenant_id=current_user.tenant_id)
    return {"message": "Master QR deleted"}

# ═══════════════════════════════════════════════════════════════════════════
# VENDOR MANAGEMENT
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/vendors")
async def create_vendor(vendor: VendorCreate, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    data = vendor.model_dump()
    if current_user.role != UserRole.SUPER_ADMIN:
        data["tenant_id"] = current_user.tenant_id
    else:
        await _validate_tenant_ref(data.get("tenant_id"))
    v = Vendor(**data)
    await db.vendors.insert_one(v.model_dump())
    return v

@api_router.get("/vendors")
async def list_vendors(current_user: User = Depends(get_current_user_hybrid)):
    query = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    vendors = await db.vendors.find(query, {"_id": 0}).sort("name", 1).to_list(1000)
    return vendors

@api_router.put("/vendors/{vendor_id}")
async def update_vendor(vendor_id: str, update: VendorUpdate, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    updates = {k: v for k, v in update.model_dump().items() if v is not None}
    result = await db.vendors.update_one({"id": vendor_id, **_tenant_scope(current_user)}, {"$set": updates})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Vendor not found")
    return {"message": "Vendor updated"}

@api_router.delete("/vendors/{vendor_id}")
async def delete_vendor(vendor_id: str, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    result = await db.vendors.delete_one({"id": vendor_id, **_tenant_scope(current_user)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Vendor not found")
    return {"message": "Vendor deleted"}

# ═══════════════════════════════════════════════════════════════════════════
# SOFTWARE LICENSE TRACKING
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/licenses")
async def create_license(lic: LicenseCreate, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    data = lic.model_dump()
    if current_user.role != UserRole.SUPER_ADMIN:
        data["tenant_id"] = current_user.tenant_id
    else:
        await _validate_tenant_ref(data.get("tenant_id"))
    license_obj = SoftwareLicense(**data)
    await db.licenses.insert_one(license_obj.model_dump())
    return license_obj

@api_router.get("/licenses")
async def list_licenses(current_user: User = Depends(get_current_user_hybrid)):
    query = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    licenses = await db.licenses.find(query, {"_id": 0}).sort("name", 1).to_list(1000)
    can_see_keys = current_user.role in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]
    for lic in licenses:
        if not can_see_keys:
            lic.pop("license_key", None)
        over = (lic.get("seats_used") or 0) - (lic.get("seats_total") or 0)
        lic["over_used"] = over > 0
        lic["seats_over"] = max(over, 0)
    return licenses

@api_router.put("/licenses/{license_id}")
async def update_license(license_id: str, update: LicenseUpdate, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    # exclude_unset lets the dates be cleared (explicit null); the other fields ignore null
    updates = update.model_dump(exclude_unset=True)
    for k in ("name", "vendor", "license_key", "seats_total", "seats_used", "cost", "license_type", "notes"):
        if k in updates and updates[k] is None:
            updates.pop(k)
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    result = await db.licenses.update_one({"id": license_id, **_tenant_scope(current_user)}, {"$set": updates})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="License not found")
    return {"message": "License updated"}

@api_router.post("/licenses/seed-demo")
async def seed_demo_licenses(current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")

    tenant_id = current_user.tenant_id
    if not tenant_id:
        raise HTTPException(status_code=400, detail="Demo licenses can only be loaded inside a company account (log in as a company admin).")
    now = datetime.now(timezone.utc)

    demo_licenses = [
        {"name": "Microsoft 365", "vendor": "Microsoft", "license_type": "subscription",
         "seats_total": 50, "seats_used": 42, "cost": 85000,
         "purchase_date": "2024-01-01", "expiry_date": "2025-12-31",
         "license_key": "M365-DEMO-XXXX-XXXX", "notes": "Company-wide Office suite"},
        {"name": "Adobe Creative Cloud", "vendor": "Adobe", "license_type": "subscription",
         "seats_total": 20, "seats_used": 12, "cost": 48000,
         "purchase_date": "2024-03-01", "expiry_date": "2025-09-30",
         "license_key": "ACC-DEMO-XXXX-XXXX", "notes": "Design team licenses"},
        {"name": "Zoom Business", "vendor": "Zoom", "license_type": "subscription",
         "seats_total": 30, "seats_used": 28, "cost": 32000,
         "purchase_date": "2024-01-15", "expiry_date": "2025-11-30",
         "license_key": "ZOOM-DEMO-XXXX-XXXX", "notes": "Video conferencing"},
        {"name": "Slack Pro", "vendor": "Slack", "license_type": "subscription",
         "seats_total": 40, "seats_used": 35, "cost": 28000,
         "purchase_date": "2024-02-01", "expiry_date": "2026-01-31",
         "license_key": "SLACK-DEMO-XXXX-XXXX", "notes": "Team communication"},
        {"name": "GitHub Enterprise", "vendor": "GitHub", "license_type": "subscription",
         "seats_total": 15, "seats_used": 11, "cost": 55000,
         "purchase_date": "2024-04-01", "expiry_date": "2025-03-31",
         "license_key": "GHE-DEMO-XXXX-XXXX", "notes": "Developer team"},
        {"name": "Antivirus Pro", "vendor": "Kaspersky", "license_type": "subscription",
         "seats_total": 100, "seats_used": 87, "cost": 18000,
         "purchase_date": "2024-01-01", "expiry_date": "2025-07-31",
         "license_key": "KAV-DEMO-XXXX-XXXX", "notes": "Endpoint protection"},
        {"name": "AutoCAD", "vendor": "Autodesk", "license_type": "perpetual",
         "seats_total": 5, "seats_used": 3, "cost": 120000,
         "purchase_date": "2023-06-01", "expiry_date": None,
         "license_key": "ACAD-DEMO-XXXX-XXXX", "notes": "Engineering team"},
    ]

    inserted = 0
    for d in demo_licenses:
        existing = await db.licenses.find_one(
            {"name": {"$regex": f"^{re.escape(d['name'])}$", "$options": "i"}, "tenant_id": tenant_id}
        )
        if not existing:
            lic = SoftwareLicense(
                tenant_id=tenant_id,
                name=d["name"], vendor=d["vendor"], license_type=d["license_type"],
                seats_total=d["seats_total"], seats_used=d["seats_used"], cost=d["cost"],
                purchase_date=d["purchase_date"], expiry_date=d["expiry_date"],
                license_key=d["license_key"], notes=d["notes"],
            )
            await db.licenses.insert_one(lic.model_dump())
            inserted += 1

    return {"message": f"{inserted} demo licenses added", "inserted": inserted}

@api_router.delete("/licenses/{license_id}")
async def delete_license(license_id: str, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    result = await db.licenses.delete_one({"id": license_id, **_tenant_scope(current_user)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="License not found")
    return {"message": "License deleted"}

# ═══════════════════════════════════════════════════════════════════════════
# API KEYS
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/auth/api-keys", response_model=ApiKey)
async def create_api_key(data: ApiKeyCreate, current_user: User = Depends(get_current_user)):
    """Generate a new API key for the current user."""
    key_obj = ApiKey(user_id=current_user.id, tenant_id=current_user.tenant_id, name=data.name)
    await db.api_keys.insert_one(key_obj.model_dump())
    return key_obj

@api_router.get("/auth/api-keys")
async def list_api_keys(current_user: User = Depends(get_current_user)):
    keys = await db.api_keys.find({"user_id": current_user.id, "is_active": True}, {"_id": 0}).to_list(50)
    # Mask the key to show only prefix + last 4 chars
    result = []
    for k in keys:
        masked = k["key"][:8] + "..." + k["key"][-4:]
        result.append({**k, "key_display": masked})
    return result

@api_router.delete("/auth/api-keys/{key_id}")
async def revoke_api_key(key_id: str, current_user: User = Depends(get_current_user)):
    key = await db.api_keys.find_one({"id": key_id, "user_id": current_user.id})
    if not key:
        raise HTTPException(status_code=404, detail="API key not found")
    await db.api_keys.update_one({"id": key_id}, {"$set": {"is_active": False}})
    return {"message": "API key revoked"}

# ═══════════════════════════════════════════════════════════════════════════
# ASSET RESERVATIONS
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/reservations")
async def create_reservation(res: ReservationCreate, current_user: User = Depends(get_current_user_hybrid)):
    asset = await db.assets.find_one({"id": res.asset_id, "is_deleted": {"$ne": True}})
    if not asset or (current_user.role != UserRole.SUPER_ADMIN and asset.get("tenant_id") != current_user.tenant_id):
        raise HTTPException(status_code=404, detail="Asset not found")
    if asset.get("status") not in ["available"]:
        raise HTTPException(status_code=400, detail="Asset is not available for reservation")
    reservation = AssetReservation(
        **res.model_dump(),
        reserved_by=current_user.id,
        tenant_id=current_user.tenant_id or asset["tenant_id"],
    )
    await db.reservations.insert_one(reservation.model_dump())
    mailer.run_in_background(notifications.notify_reservation(db, reservation.id, "created", current_user.id))
    return reservation

@api_router.get("/reservations")
async def list_reservations(current_user: User = Depends(get_current_user_hybrid)):
    query = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    if current_user.role == UserRole.EMPLOYEE:
        query["reserved_by"] = current_user.id
    reservations = await db.reservations.find(query, {"_id": 0}).sort("created_at", -1).to_list(500)
    asset_ids = list({r.get("asset_id") for r in reservations if r.get("asset_id")})
    assets_by_id = {a["id"]: a async for a in db.assets.find({"id": {"$in": asset_ids}}, {"_id": 0, "id": 1, "asset_tag": 1, "product_id": 1})} if asset_ids else {}
    prod_ids = list({a.get("product_id") for a in assets_by_id.values() if a.get("product_id")})
    prod_names = {p["id"]: p.get("name") async for p in db.products.find({"id": {"$in": prod_ids}}, {"_id": 0, "id": 1, "name": 1})} if prod_ids else {}
    user_names = await _user_names([r.get("reserved_by") for r in reservations])
    for r in reservations:
        a = assets_by_id.get(r.get("asset_id"), {})
        r["asset_tag"] = a.get("asset_tag", "")
        r["asset_name"] = prod_names.get(a.get("product_id")) or a.get("asset_tag") or "Unknown asset"
        r["reserved_by_name"] = user_names.get(r.get("reserved_by"), "Unknown user")
    return reservations

@api_router.put("/reservations/{reservation_id}")
async def update_reservation(reservation_id: str, status: str, current_user: User = Depends(get_current_user_hybrid)):
    """Approve, reject, or cancel a reservation. status: approved|rejected|cancelled"""
    valid = {"approved", "rejected", "cancelled", "completed"}
    if status not in valid:
        raise HTTPException(status_code=400, detail=f"status must be one of {valid}")
    res = await db.reservations.find_one({"id": reservation_id})
    if not res:
        raise HTTPException(status_code=404, detail="Reservation not found")
    _assert_same_tenant(current_user, res.get("tenant_id"))
    if status == "cancelled" and res["reserved_by"] != current_user.id:
        if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
            raise HTTPException(status_code=403, detail="Access denied")
    elif status in {"approved", "rejected"} and current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    await db.reservations.update_one({"id": reservation_id}, {"$set": {"status": status}})
    mailer.run_in_background(notifications.notify_reservation(db, reservation_id, status, current_user.id))
    return {"message": f"Reservation {status}"}

@api_router.delete("/reservations/{reservation_id}")
async def delete_reservation(reservation_id: str, current_user: User = Depends(get_current_user_hybrid)):
    res = await db.reservations.find_one({"id": reservation_id})
    if not res:
        raise HTTPException(status_code=404, detail="Reservation not found")
    _assert_same_tenant(current_user, res.get("tenant_id"))
    if res["reserved_by"] != current_user.id and current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    await db.reservations.delete_one({"id": reservation_id})
    return {"message": "Reservation deleted"}

# ═══════════════════════════════════════════════════════════════════════════
# TICKET COMMENTS
# ═══════════════════════════════════════════════════════════════════════════

async def _get_ticket_for_user(ticket_id: str, user: User) -> dict:
    """Load a ticket the caller may see: own tenant only, and employees only the tickets they raised (else 404)."""
    ticket = await db.tickets.find_one({"id": ticket_id})
    if not ticket or (user.role != UserRole.SUPER_ADMIN and ticket.get("tenant_id") != user.tenant_id) \
            or (user.role == UserRole.EMPLOYEE and ticket.get("created_by") != user.id):
        raise HTTPException(status_code=404, detail="Ticket not found")
    return ticket

@api_router.post("/tickets/{ticket_id}/comments")
async def add_comment(ticket_id: str, body: TicketCommentCreate, current_user: User = Depends(get_current_user_hybrid)):
    ticket = await _get_ticket_for_user(ticket_id, current_user)
    comment = TicketComment(
        ticket_id=ticket_id,
        author_id=current_user.id,
        author_name=current_user.name,
        content=body.content,
    )
    await db.ticket_comments.insert_one(comment.model_dump())
    await db.tickets.update_one({"id": ticket_id}, {"$set": {"updated_at": datetime.now(timezone.utc).isoformat()}})
    mailer.run_in_background(notifications.notify_ticket_comment(db, ticket_id, current_user.id, current_user.name, body.content))
    return comment

@api_router.get("/tickets/{ticket_id}/comments")
async def get_comments(ticket_id: str, current_user: User = Depends(get_current_user_hybrid)):
    await _get_ticket_for_user(ticket_id, current_user)
    comments = await db.ticket_comments.find({"ticket_id": ticket_id}, {"_id": 0}).sort("created_at", 1).to_list(500)
    return comments

@api_router.delete("/tickets/{ticket_id}/comments/{comment_id}")
async def delete_comment(ticket_id: str, comment_id: str, current_user: User = Depends(get_current_user_hybrid)):
    await _get_ticket_for_user(ticket_id, current_user)
    comment = await db.ticket_comments.find_one({"id": comment_id, "ticket_id": ticket_id})
    if not comment:
        raise HTTPException(status_code=404, detail="Comment not found")
    if comment["author_id"] != current_user.id and current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    await db.ticket_comments.delete_one({"id": comment_id})
    return {"message": "Comment deleted"}

# ═══════════════════════════════════════════════════════════════════════════
# ASSET TRANSFER REQUESTS
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/transfers")
async def create_transfer(req: TransferCreate, current_user: User = Depends(get_current_user_hybrid)):
    asset = await db.assets.find_one({"id": req.asset_id, "is_deleted": {"$ne": True}})
    if not asset or (current_user.role != UserRole.SUPER_ADMIN and asset.get("tenant_id") != current_user.tenant_id):
        raise HTTPException(status_code=404, detail="Asset not found")
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER] and asset.get("assigned_to") != current_user.id:
        raise HTTPException(status_code=403, detail="You can only transfer assets assigned to you")
    target = await db.users.find_one({"id": req.to_user_id}, {"_id": 0, "tenant_id": 1})
    if not target or target.get("tenant_id") != asset.get("tenant_id"):
        raise HTTPException(status_code=404, detail="Recipient user not found")
    transfer = AssetTransfer(
        asset_id=req.asset_id,
        asset_tag=asset.get("asset_tag", ""),
        from_user_id=asset.get("assigned_to", current_user.id),
        to_user_id=req.to_user_id,
        requested_by=current_user.id,
        tenant_id=current_user.tenant_id or asset["tenant_id"],
        reason=req.reason,
    )
    await db.asset_transfers.insert_one(transfer.model_dump())
    mailer.run_in_background(notifications.notify_transfer(db, transfer.id, "requested", current_user.id))
    return transfer

@api_router.get("/transfers")
async def list_transfers(current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role == UserRole.SUPER_ADMIN:
        query = {}
    elif current_user.role in [UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        query = {"tenant_id": current_user.tenant_id}
    else:
        query = {"$or": [{"from_user_id": current_user.id}, {"to_user_id": current_user.id}, {"requested_by": current_user.id}]}
    transfers = await db.asset_transfers.find(query, {"_id": 0}).sort("created_at", -1).to_list(500)
    return transfers

@api_router.put("/transfers/{transfer_id}")
async def update_transfer(transfer_id: str, action: str, current_user: User = Depends(get_current_user_hybrid)):
    """action: approved|rejected|completed|cancelled"""
    valid = {"approved", "rejected", "completed", "cancelled"}
    if action not in valid:
        raise HTTPException(status_code=400, detail=f"action must be one of {valid}")
    transfer = await db.asset_transfers.find_one({"id": transfer_id})
    if not transfer:
        raise HTTPException(status_code=404, detail="Transfer not found")
    _assert_same_tenant(current_user, transfer.get("tenant_id"))
    is_manager = current_user.role in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]
    if action in {"rejected", "completed"} and not is_manager:
        raise HTTPException(status_code=403, detail="Access denied")
    if action == "cancelled" and not is_manager and transfer.get("requested_by") != current_user.id:
        raise HTTPException(status_code=403, detail="Access denied")
    updates: dict = {"status": action}
    if action == "approved":
        if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
            raise HTTPException(status_code=403, detail="Access denied")
        updates["approved_by"] = current_user.id
        updates["approved_at"] = datetime.now(timezone.utc).isoformat()
    if action == "completed":
        # Actually move the asset
        before = await db.assets.find_one({"id": transfer["asset_id"]}, {"_id": 0})
        await db.assets.update_one(
            {"id": transfer["asset_id"]},
            {"$set": {"assigned_to": transfer["to_user_id"], "status": "assigned"}}
        )
        previous = (await _holder_of(before)) if before else transfer.get("from_user_id")
        names = await _user_names([previous, transfer["to_user_id"]])
        await _record_history(
            transfer["asset_id"], "transferred", current_user.id,
            f"Transferred from {names.get(previous, 'store')} to {names.get(transfer['to_user_id'], transfer['to_user_id'])}",
            from_user_id=previous, to_user_id=transfer["to_user_id"],
        )
        await write_audit_log(current_user.id, "transfer_complete", "asset", transfer["asset_id"],
                              f"Transferred to {transfer['to_user_id']}", tenant_id=current_user.tenant_id)
    await db.asset_transfers.update_one({"id": transfer_id}, {"$set": updates})
    mailer.run_in_background(notifications.notify_transfer(db, transfer_id, action, current_user.id))
    return {"message": f"Transfer {action}"}

# ═══════════════════════════════════════════════════════════════════════════
# CUSTOM FIELDS
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/custom-fields")
async def create_custom_field(field: CustomFieldCreate, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    data = field.model_dump()
    if current_user.role != UserRole.SUPER_ADMIN:
        data["tenant_id"] = current_user.tenant_id
    cf = CustomField(**data)
    await db.custom_fields.insert_one(cf.model_dump())
    return cf

@api_router.get("/custom-fields")
async def list_custom_fields(current_user: User = Depends(get_current_user_hybrid)):
    query = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    fields = await db.custom_fields.find(query, {"_id": 0}).sort("field_label", 1).to_list(200)
    return fields

@api_router.delete("/custom-fields/{field_id}")
async def delete_custom_field(field_id: str, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    result = await db.custom_fields.delete_one({"id": field_id, **_tenant_scope(current_user)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Custom field not found")
    return {"message": "Custom field deleted"}

@api_router.put("/assets/{asset_id}/custom-values")
async def set_custom_values(asset_id: str, values: dict, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    await _get_asset_for_user(asset_id, current_user)
    result = await db.assets.update_one({"id": asset_id}, {"$set": {"custom_values": values}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Asset not found")
    return {"message": "Custom values updated"}

# ═══════════════════════════════════════════════════════════════════════════
# BULK EDIT ASSETS
# ═══════════════════════════════════════════════════════════════════════════

@api_router.put("/assets/bulk-update")
async def bulk_update_assets(body: BulkAssetUpdate, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    if not body.ids:
        raise HTTPException(status_code=400, detail="No asset IDs provided")
    updates = {}
    if body.status is not None:
        updates["status"] = body.status.value
    if body.location is not None:
        updates["location"] = body.location
    if body.department_id is not None:
        updates["department_id"] = body.department_id
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    query = {"id": {"$in": body.ids}}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id
    if body.department_id:
        dept = await db.departments.find_one({"id": body.department_id}, {"_id": 0, "tenant_id": 1})
        if not dept:
            raise HTTPException(status_code=400, detail="Department not found")
        if current_user.role == UserRole.SUPER_ADMIN:
            query["tenant_id"] = dept.get("tenant_id")   # only touch assets of the department's own company
        else:
            await _assert_department_in_tenant(body.department_id, current_user.tenant_id)
    ops: dict = {"$set": updates}
    if updates.get("status") in ("available", "disposed"):
        ops["$unset"] = {"assigned_to": "", "checked_out_to": ""}
    result = await db.assets.update_many(query, ops)
    await write_audit_log(current_user.id, "bulk_update", "assets", ",".join(body.ids), f"{result.modified_count} assets updated", tenant_id=current_user.tenant_id)
    return {"updated": result.modified_count}

@api_router.post("/assets/bulk-dispatch")
async def bulk_dispatch_assets(body: BulkAssetDispatch, current_user: User = Depends(get_current_user_hybrid)):
    """Dispatch multiple in-store (available) asset units to one employee in a single action."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    if not body.ids:
        raise HTTPException(status_code=400, detail="No asset IDs provided")

    query = {"id": {"$in": body.ids}, "is_deleted": {"$ne": True}}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id

    assets = await db.assets.find(query, {"_id": 0, "photo_url": 0}).to_list(len(body.ids))
    found_ids = {a["id"] for a in assets}
    missing = [i for i in body.ids if i not in found_ids]
    if missing:
        raise HTTPException(status_code=404, detail=f"Assets not found: {', '.join(missing)}")
    not_available = [a["asset_tag"] for a in assets if a["status"] != AssetStatus.AVAILABLE]
    if not_available:
        raise HTTPException(status_code=409, detail=f"Not in store (already dispatched/unavailable): {', '.join(not_available)}")

    recipient = await db.users.find_one({"id": body.assigned_to}, {"_id": 0, "email": 1, "name": 1, "tenant_id": 1})
    # The recipient must belong to the same tenant as the assets, otherwise a unit could be handed to another tenant's user.
    if not recipient or any(a.get("tenant_id") != recipient.get("tenant_id") for a in assets):
        raise HTTPException(status_code=404, detail="Recipient user not found")

    now = datetime.now(timezone.utc).isoformat()
    destination = body.location.strip()
    claim_fields = {"assigned_to": body.assigned_to, "assigned_date": now, "status": AssetStatus.ASSIGNED}
    if destination:
        claim_fields["location"] = destination  # the units now live at the dispatch destination
    # Re-check availability in the write itself so two simultaneous dispatches cannot both claim a unit.
    await db.assets.update_many(
        {"id": {"$in": body.ids}, "status": AssetStatus.AVAILABLE, "is_deleted": {"$ne": True}},
        {"$set": claim_fields}
    )
    claimed_ids = {a["id"] async for a in db.assets.find(
        {"id": {"$in": body.ids}, "assigned_to": body.assigned_to, "assigned_date": now}, {"_id": 0, "id": 1})}
    dispatched = [a for a in assets if a["id"] in claimed_ids]
    skipped = [a["asset_tag"] for a in assets if a["id"] not in claimed_ids]
    if not dispatched:
        raise HTTPException(status_code=409, detail=f"Not in store (already dispatched/unavailable): {', '.join(skipped)}")

    history_note = (f"Dispatched from store to {recipient.get('name', body.assigned_to)}"
                    + (f" — destination: {destination}" if destination else "")
                    + (f" — {body.notes}" if body.notes else ""))
    recipient_name = recipient.get("name") or recipient.get("email") or body.assigned_to
    await db.asset_history.insert_many([
        AssetHistory(asset_id=a["id"], action="dispatched", performed_by=current_user.id, notes=history_note,
                     to_user_id=body.assigned_to, to_user_name=recipient_name).model_dump()
        for a in dispatched
    ])
    await write_audit_log(current_user.id, "bulk_dispatch", "assets", ",".join(a["id"] for a in dispatched), f"{len(dispatched)} assets dispatched to {body.assigned_to}", tenant_id=current_user.tenant_id)

    if recipient.get("email"):
        tags = ", ".join(a["asset_tag"] for a in dispatched)
        await send_alert_email(
            recipient["email"],
            "📦 Assets Dispatched to You",
            [f"{len(dispatched)} unit(s) dispatched: {tags}"] + ([f"Destination: {destination}"] if destination else []),
            "The following assets have been dispatched to you from store:"
        )

    return {"dispatched": len(dispatched), "skipped": skipped}

# ═══════════════════════════════════════════════════════════════════════════
# ASSET PHOTO UPLOAD
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/assets/{asset_id}/photo")
async def upload_asset_photo(asset_id: str, file: UploadFile = File(...), current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    if file.content_type not in ["image/jpeg", "image/png", "image/webp", "image/gif"]:
        raise HTTPException(status_code=400, detail="Only JPEG, PNG, WEBP, GIF images allowed")
    content = await file.read()
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Image must be under 5MB")
    await _get_asset_for_user(asset_id, current_user)
    import base64
    b64 = base64.b64encode(content).decode()
    photo_data_url = f"data:{file.content_type};base64,{b64}"
    result = await db.assets.update_one({"id": asset_id}, {"$set": {"photo_url": photo_data_url}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Asset not found")
    return {"message": "Photo uploaded", "photo_url": photo_data_url[:100] + "..."}

@api_router.delete("/assets/{asset_id}/photo")
async def delete_asset_photo(asset_id: str, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    await _get_asset_for_user(asset_id, current_user)
    result = await db.assets.update_one({"id": asset_id}, {"$unset": {"photo_url": ""}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Asset not found")
    return {"message": "Photo removed"}

# ═══════════════════════════════════════════════════════════════════════════
# DASHBOARD CHARTS DATA
# ═══════════════════════════════════════════════════════════════════════════

def _last_months(now: datetime, n: int = 6) -> list:
    """The last n calendar months, oldest first, as (first day of the month, label like 'Oct 2026', key like '2026-10')."""
    out = []
    for back in range(n - 1, -1, -1):
        year, month = now.year, now.month - back
        while month <= 0:
            month += 12
            year -= 1
        first = datetime(year, month, 1, tzinfo=timezone.utc)
        out.append((first, first.strftime("%b %Y"), first.strftime("%Y-%m")))
    return out

async def _count_by_field(collection, match: dict, field: str) -> dict:
    """{value: count} for one field, computed inside the database in a single query."""
    rows = await collection.aggregate([{"$match": match}, {"$group": {"_id": field, "n": {"$sum": 1}}}]).to_list(100)
    return {r["_id"]: r["n"] for r in rows}

async def _monthly_counts(collection, match: dict, since_iso: str) -> dict:
    """{'YYYY-MM': count} of documents created since the given time, in a single query (created_at is an ISO string)."""
    rows = await collection.aggregate([
        {"$match": {**match, "created_at": {"$gte": since_iso}}},
        {"$group": {"_id": {"$substrCP": ["$created_at", 0, 7]}, "n": {"$sum": 1}}},
    ]).to_list(60)
    return {r["_id"]: r["n"] for r in rows}

@api_router.get("/dashboard/charts")
async def get_dashboard_charts(current_user: User = Depends(get_current_user_hybrid)):
    tenant_q = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    now = datetime.now(timezone.utc)
    months = _last_months(now, 6)
    since_iso = months[0][0].isoformat()

    # Every query below is independent, so they all run at the same time. This endpoint used to make ~22 queries
    # one after another (each a round trip to the database); it now takes roughly the time of one.
    (asset_counts, order_counts, ticket_counts, ticket_status_counts,
     licenses_raw, category_docs, product_docs, asset_groups) = await asyncio.gather(
        _count_by_field(db.assets, {**tenant_q, "is_deleted": {"$ne": True}}, "$status"),
        _monthly_counts(db.orders, tenant_q, since_iso),
        _monthly_counts(db.tickets, tenant_q, since_iso),
        _count_by_field(db.tickets, tenant_q, "$status"),
        db.licenses.find(tenant_q, {"_id": 0}).to_list(100),
        db.product_categories.find({}, {"_id": 0, "key": 1, "name": 1}).to_list(1000),
        db.products.find({}, {"_id": 0, "id": 1, "category": 1}).to_list(10000),
        db.assets.aggregate([
            {"$match": {**tenant_q, "is_deleted": {"$ne": True}}},
            {"$group": {"_id": "$product_id", "n": {"$sum": 1}, "value": {"$sum": {"$ifNull": ["$purchase_price", 0]}}}},
        ]).to_list(10000),
    )

    # Asset status breakdown
    statuses = ["available", "assigned", "in_use", "under_maintenance", "disposed", "checked_out"]
    asset_status_data = [{"name": s.replace("_", " ").title(), "value": asset_counts[s]} for s in statuses if asset_counts.get(s, 0) > 0]

    # Monthly orders and ticket trends (last 6 months)
    monthly_orders = [{"month": label, "orders": order_counts.get(key, 0)} for _, label, key in months]
    ticket_trends = [{"month": label, "tickets": ticket_counts.get(key, 0)} for _, label, key in months]

    # Ticket by status
    ticket_statuses = ["open", "in_progress", "resolved", "closed"]
    ticket_status_data = [{"name": s.replace("_", " ").title(), "value": ticket_status_counts[s]} for s in ticket_statuses if ticket_status_counts.get(s, 0) > 0]

    # License seat utilization
    # (licences sharing a name are merged into one bar, e.g. the same product across tenants)
    lic_merged: dict = {}
    for lic in licenses_raw:
        name = lic.get("name", "Unknown")
        key = name.strip().lower()
        row = lic_merged.setdefault(key, {"name": name, "used": 0, "total": 0})
        row["used"] += lic.get("seats_used", 0) or 0
        row["total"] += lic.get("seats_total", 0) or 0
    license_utilization = [
        {"name": r["name"], "used": r["used"], "available": max(0, r["total"] - r["used"]), "total": r["total"]}
        for r in lic_merged.values()
    ]

    # Assets and purchase value per product category (names come from the global category list)
    cat_names = {c["key"]: c["name"] for c in category_docs}
    prod_key = {p["id"]: _category_key(p.get("category")) for p in product_docs}
    per_cat: dict = {}
    for g in asset_groups:
        k = prod_key.get(g["_id"], "")
        row = per_cat.setdefault(k, {"name": cat_names.get(k, "Uncategorised") if k else "Uncategorised", "value": 0, "total_value": 0.0})
        row["value"] += g["n"]
        row["total_value"] += g["value"] or 0
    assets_by_category = sorted(per_cat.values(), key=lambda r: -r["value"])

    return {
        "asset_status": asset_status_data,
        "assets_by_category": assets_by_category,
        "monthly_orders": monthly_orders,
        "ticket_trends": ticket_trends,
        "ticket_status": ticket_status_data,
        "license_utilization": license_utilization,
    }

# ═══════════════════════════════════════════════════════════════════════════
# ADVANCED REPORTS
# ═══════════════════════════════════════════════════════════════════════════

@api_router.get("/expiring")
async def get_expiring(days: int = Query(60, ge=1, le=365), current_user: User = Depends(get_current_user)):
    """Everything expiring soon (warranty / licence / AMC) plus over-used licences, for the Expiring Soon page."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    tid = None if current_user.role == UserRole.SUPER_ADMIN else current_user.tenant_id
    items = await _collect_expiring(tid, days)
    return {"items": items, "summary": _summarize_expiring(items), "over_used_licenses": await _over_used_licenses(tid)}

@api_router.get("/dashboard/attention")
async def get_dashboard_attention(current_user: User = Depends(get_current_user)):
    """Small 'needs attention' payload for the dashboard: expiries, over-used licences, SLA-breached tickets."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER, UserRole.HELPDESK_AGENT]:
        raise HTTPException(status_code=403, detail="Access denied")
    tid = None if current_user.role == UserRole.SUPER_ADMIN else current_user.tenant_id
    tq = {"tenant_id": tid} if tid else {}
    now_iso = datetime.now(timezone.utc).isoformat()
    soon_iso = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
    open_q = {**tq, "status": {"$in": ["open", "in_progress"]}}
    sla_breached, sla_due_soon = await asyncio.gather(
        db.tickets.count_documents({**open_q, "sla_due_at": {"$lt": now_iso}}),
        db.tickets.count_documents({**open_q, "sla_due_at": {"$gte": now_iso, "$lte": soon_iso}}),
    )
    result = {
        "sla_breached": sla_breached, "sla_due_soon": sla_due_soon,
        "expiring_30": 0, "expired": 0, "over_used_licenses": 0, "top": [],
    }
    if current_user.role != UserRole.HELPDESK_AGENT:
        items, over_used = await asyncio.gather(_collect_expiring(tid, 30), _over_used_licenses(tid))
        summary = _summarize_expiring(items)
        result.update({"expiring_30": summary["within_30"], "expired": summary["expired"],
                       "over_used_licenses": len(over_used), "top": items[:5]})
    return result

@api_router.get("/reports/assets-by-department")
async def report_assets_by_department(current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    tenant_q = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    departments = await db.departments.find(tenant_q, {"_id": 0}).to_list(200)
    now = datetime.now(timezone.utc)

    async def dept_row(dept: dict) -> dict:
        assets = await db.assets.find({"department_id": dept["id"], "is_deleted": {"$ne": True}}, {"_id": 0, "photo_url": 0}).to_list(10000)
        count = len(assets)
        total_value = sum(a.get("purchase_price") or 0 for a in assets)
        current_value = sum(_depreciated_value(a, now) for a in assets)
        amc_cost = 0.0
        if assets:
            async for c in db.amc_contracts.find({"asset_id": {"$in": [a["id"] for a in assets]}, "status": {"$nin": ["cancelled", "terminated"]}},
                                                 {"_id": 0, "annual_cost": 1}):
                amc_cost += c.get("annual_cost") or 0
        return {"department": dept["name"], "asset_count": count, "total_value": total_value,
                "current_value": round(current_value, 2), "depreciation": round(total_value - current_value, 2),
                "amc_annual_cost": round(amc_cost, 2)}

    # One task per department, run together instead of department after department.
    result = list(await asyncio.gather(*[dept_row(d) for d in departments]))
    # Add unassigned
    no_dept = await db.assets.count_documents({**tenant_q, "department_id": None, "is_deleted": {"$ne": True}})
    if no_dept > 0:
        result.append({"department": "No Department", "asset_count": no_dept, "total_value": 0,
                       "current_value": 0, "depreciation": 0, "amc_annual_cost": 0})
    return result

def _depreciated_value(a: dict, now: datetime) -> float:
    """Current book value of an asset using its own depreciation settings (same rules as the depreciation report)."""
    raw = a.get("purchase_date") or a.get("created_at")
    try:
        bought = datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else now
        if bought.tzinfo is None:
            bought = bought.replace(tzinfo=timezone.utc)
    except Exception:
        bought = now
    years = max((now - bought).days / 365.25, 0)
    price = a.get("purchase_price") or 0
    rate = (a.get("depreciation_rate") or 20) / 100
    salvage = a.get("salvage_value") or 0
    method = a.get("depreciation_method") or "straight_line"
    if method == "straight_line":
        return max(salvage, price - (price - salvage) * rate * years)
    if method == "declining_balance":
        return max(salvage, price * ((1 - rate) ** years))
    return price

@api_router.post("/reports/summary/send-me")
async def send_summary_to_me(current_user: User = Depends(get_current_user_hybrid)):
    """Email the weekly-style summary to the current user right now."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    tid = None if current_user.role == UserRole.SUPER_ADMIN else current_user.tenant_id
    lines = await _tenant_summary_lines(tid)
    sent = await send_alert_email(current_user.email, "Asset Management summary", lines,
                                  intro=f"Summary as of {datetime.now(timezone.utc).strftime('%Y-%m-%d')}:")
    return {"sent": bool(sent), "lines": lines}

@api_router.get("/reports/maintenance-costs")
async def report_maintenance_costs(current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    tenant_q = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    now = datetime.now(timezone.utc)
    monthly_costs = []
    for i in range(5, -1, -1):
        # step back by whole calendar months (30-day jumps repeated or skipped months)
        m_index = now.year * 12 + (now.month - 1) - i
        month_start = datetime(m_index // 12, m_index % 12 + 1, 1, tzinfo=timezone.utc)
        if i == 0:
            month_end = now
        else:
            n_index = m_index + 1
            month_end = datetime(n_index // 12, n_index % 12 + 1, 1, tzinfo=timezone.utc)
        records = await db.maintenance_schedules.find(
            {**tenant_q, "completed_date": {"$gte": month_start.isoformat(), "$lt": month_end.isoformat()}},
            {"cost": 1}
        ).to_list(10000)
        total = sum((r.get("cost") or 0) for r in records)
        monthly_costs.append({"month": month_start.strftime("%b %Y"), "cost": round(total, 2)})
    return monthly_costs

@api_router.get("/reports/expiring-warranties")
async def report_expiring_warranties(
    days: int = Query(90, ge=1, le=365),
    current_user: User = Depends(get_current_user_hybrid)
):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    tenant_q = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    cutoff = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
    today = datetime.now(timezone.utc).isoformat()
    assets = await db.assets.find(
        {**tenant_q, "warranty_end_date": {"$gte": today, "$lte": cutoff}, "is_deleted": {"$ne": True}},
        {"_id": 0}
    ).sort("warranty_end_date", 1).to_list(500)
    return assets

@api_router.get("/reports/asset-depreciation")
async def report_asset_depreciation(current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    tenant_q = {} if current_user.role == UserRole.SUPER_ADMIN else {"tenant_id": current_user.tenant_id}
    # Include assets even without purchase_price so report is never empty
    assets = await db.assets.find({**tenant_q, "is_deleted": {"$ne": True}}, {"_id": 0, "photo_url": 0}).to_list(1000)
    now = datetime.now(timezone.utc)
    result = []
    for a in assets:
        # Fall back to created_at if purchase_date not set
        purchase_date_str = a.get("purchase_date") or a.get("created_at")
        if not purchase_date_str:
            purchase_date_str = now.isoformat()
        try:
            if isinstance(purchase_date_str, datetime):
                purchase_date = purchase_date_str
            else:
                purchase_date = datetime.fromisoformat(str(purchase_date_str).replace("Z", "+00:00"))
            # Date-only strings parse as naive; treat as UTC so subtraction works
            if purchase_date.tzinfo is None:
                purchase_date = purchase_date.replace(tzinfo=timezone.utc)
        except Exception:
            purchase_date = now
        years = max((now - purchase_date).days / 365.25, 0)
        price = a.get("purchase_price") or 0
        rate = (a.get("depreciation_rate") or 20) / 100
        salvage = a.get("salvage_value") or 0
        method = a.get("depreciation_method") or "straight_line"
        if method == "straight_line":
            annual_dep = (price - salvage) * rate
            current_val = max(salvage, price - annual_dep * years)
        elif method == "declining_balance":
            current_val = max(salvage, price * ((1 - rate) ** years))
        else:
            current_val = price
        result.append({
            "asset_tag": a.get("asset_tag"), "serial_number": a.get("serial_number"),
            "purchase_price": price, "current_value": round(current_val, 2),
            "depreciation": round(price - current_val, 2), "years_old": round(years, 1)
        })
    return result

# ═══════════════════════════════════════════════════════════════════════════
# ACTIVITY FEED
# ═══════════════════════════════════════════════════════════════════════════

@api_router.get("/activity-feed")
async def get_activity_feed(
    page: int = Query(1, ge=1),
    limit: int = Query(30, ge=1, le=100),
    action_type: Optional[str] = Query(None, description="Filter by action type"),
    resource_type: Optional[str] = Query(None, description="Filter by resource type"),
    date_from: Optional[str] = Query(None, description="Filter from date (ISO)"),
    date_to: Optional[str] = Query(None, description="Filter to date (ISO)"),
    user_id: Optional[str] = Query(None, description="Filter by user ID"),
    current_user: User = Depends(get_current_user_hybrid)
):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    skip = (page - 1) * limit
    query: dict = {}
    if current_user.role != UserRole.SUPER_ADMIN:
        query.update(await _tenant_audit_scope(current_user.tenant_id))
    if action_type:
        query["action"] = action_type
    if resource_type:
        query["resource"] = resource_type
    if user_id:
        # keep the super-admin exclusion for tenant users even when filtering by user
        if "user_id" in query:
            query["$and"] = [{"user_id": query.pop("user_id")}, {"user_id": user_id}]
        else:
            query["user_id"] = user_id
    if date_from or date_to:
        ts_filter: dict = {}
        if date_from:
            ts_filter["$gte"] = date_from
        if date_to:
            ts_filter["$lte"] = date_to
        query["timestamp"] = ts_filter
    activities = await db.audit_log.find(query, {"_id": 0}).sort("timestamp", -1).skip(skip).limit(limit).to_list(limit)
    uids = list({a["user_id"] for a in activities if a.get("user_id")})
    names = {}
    if uids:
        async for u in db.users.find({"id": {"$in": uids}}, {"_id": 0, "id": 1, "name": 1, "email": 1}):
            names[u["id"]] = u.get("name") or u.get("email") or "Unknown"
    tids = list({a["tenant_id"] for a in activities if a.get("tenant_id")})
    tenant_names = {}
    if tids:
        async for t in db.tenants.find({"id": {"$in": tids}}, {"_id": 0, "id": 1, "name": 1}):
            tenant_names[t["id"]] = t.get("name")
    for a in activities:
        a["tenant_name"] = tenant_names.get(a.get("tenant_id"))
        a["user_name"] = a.get("user_name") or names.get(a.get("user_id")) or "System"
    return activities

# ═══════════════════════════════════════════════════════════════════════════
# RECURRING MAINTENANCE — when completing, auto-schedule next if interval set
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/maintenance/{maintenance_id}/complete")
async def complete_maintenance(
    maintenance_id: str,
    body: MaintenanceComplete = MaintenanceComplete(),
    current_user: User = Depends(get_current_user_hybrid)
):
    """Mark maintenance as completed and optionally schedule the next one."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    maint = await db.maintenance_schedules.find_one({"id": maintenance_id})
    if not maint:
        raise HTTPException(status_code=404, detail="Maintenance record not found")
    _assert_same_tenant(current_user, maint.get("tenant_id"))
    completed_date = datetime.now(timezone.utc).isoformat()
    await db.maintenance_schedules.update_one(
        {"id": maintenance_id},
        {"$set": {"status": "completed", "completed_date": completed_date, "cost": body.cost, "notes": body.notes}}
    )
    next_id = None
    if body.recurrence_days > 0:
        next_date = (datetime.now(timezone.utc) + timedelta(days=body.recurrence_days)).isoformat()
        next_maint = MaintenanceSchedule(
            asset_id=maint["asset_id"],
            tenant_id=maint["tenant_id"],
            title=maint["title"],
            description=maint.get("description", ""),
            scheduled_date=next_date,
            assigned_to=maint.get("assigned_to"),
            maintenance_type=maint.get("maintenance_type", "preventive"),
        )
        await db.maintenance_schedules.insert_one(next_maint.model_dump())
        next_id = next_maint.id
    mailer.run_in_background(notifications.notify_maintenance(db, maintenance_id, "completed", current_user.id))
    return {"message": "Maintenance completed", "next_maintenance_id": next_id}

# ═══════════════════════════════════════════════════════════════════════════
# DATABASE INDEXES FOR NEW COLLECTIONS
# ═══════════════════════════════════════════════════════════════════════════
# (Indexes added in startup event below)

# Helper to check tier limits
async def check_tier_limit(tenant_id: str, resource: str):
    """Check if tenant has reached their tier limit for a resource. Raises HTTPException if exceeded."""
    if not tenant_id:
        return  # Super admin or no tenant
    
    tenant = await db.tenants.find_one({"id": tenant_id}, {"_id": 0})
    if not tenant:
        return
    
    # Self-signup tenants store subscription_tier_id as null. Enforcement stays as before for them
    # (turning limits on retroactively would lock existing customers out), so only a real tier is enforced.
    tier_id = tenant.get("subscription_tier_id")
    if not tier_id:
        return
    tier = await db.subscription_tiers.find_one({"id": tier_id}, {"_id": 0})
    if not tier:
        return
    
    limits = tier.get("limits", {})
    
    if resource == "users":
        limit = limits.get("max_users", 3)
        if limit == -1:
            return
        count = await db.users.count_documents({"tenant_id": tenant_id})
        if count >= limit:
            raise HTTPException(status_code=403, detail=f"User limit reached ({limit}). Upgrade your subscription plan.")
    
    elif resource == "assets":
        limit = limits.get("max_assets", 10)
        if limit == -1:
            return
        count = await db.assets.count_documents({"tenant_id": tenant_id})
        if count >= limit:
            raise HTTPException(status_code=403, detail=f"Asset limit reached ({limit}). Upgrade your subscription plan.")
    
    elif resource == "orders":
        limit = limits.get("max_orders_per_month", 5)
        if limit == -1:
            return
        month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        count = await db.orders.count_documents({"tenant_id": tenant_id, "created_at": {"$gte": month_start.isoformat()}})
        if count >= limit:
            raise HTTPException(status_code=403, detail=f"Monthly order limit reached ({limit}). Upgrade your subscription plan.")
    
    elif resource == "tickets":
        limit = limits.get("max_tickets_per_month", 10)
        if limit == -1:
            return
        month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        count = await db.tickets.count_documents({"tenant_id": tenant_id, "created_at": {"$gte": month_start.isoformat()}})
        if count >= limit:
            raise HTTPException(status_code=403, detail=f"Monthly ticket limit reached ({limit}). Upgrade your subscription plan.")

# ═══════════════════════════════════════════════════════════════════════════
# FEATURE 13: DUPLICATE SERIAL NUMBER CHECK
# ═══════════════════════════════════════════════════════════════════════════

@api_router.get("/assets/lookup")
async def lookup_asset_by_code(
    code: str = Query(..., min_length=1, max_length=200, description="Scanned serial number, asset tag or asset id"),
    current_user: User = Depends(get_current_user_hybrid)
):
    """Find an asset from a scanned code (serial number, asset tag or id), scoped to the caller's tenant."""
    code = code.strip()
    ci = {"$regex": f"^{re.escape(code)}$", "$options": "i"}
    query: dict = {
        "is_deleted": {"$ne": True},
        "$or": [{"id": code}, {"serial_number": ci}, {"asset_tag": ci}],
    }
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id
    asset = await db.assets.find_one(query, {"_id": 0})
    if not asset:
        return {"found": False}
    product = await db.products.find_one({"id": asset.get("product_id")}, {"_id": 0, "name": 1, "category": 1})
    assigned_name = None
    if asset.get("assigned_to"):
        u = await db.users.find_one({"id": asset["assigned_to"]}, {"_id": 0, "name": 1, "email": 1})
        assigned_name = (u or {}).get("name") or (u or {}).get("email")
    return {
        "found": True,
        "asset": asset,
        "product_name": (product or {}).get("name"),
        "product_category": (product or {}).get("category"),
        "assigned_name": assigned_name,
    }

@api_router.get("/assets/check-serial")
async def check_serial_number(
    serial_number: str = Query(...),
    tenant_id: str = Query(...),
    current_user: User = Depends(get_current_user_hybrid)
):
    query = {"serial_number": {"$regex": f"^{re.escape(serial_number)}$", "$options": "i"}, "is_deleted": {"$ne": True}}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id
    elif tenant_id:
        query["tenant_id"] = tenant_id
    existing = await db.assets.find_one(query, {"_id": 0, "asset_tag": 1, "id": 1})
    if existing:
        return {"exists": True, "asset_tag": existing.get("asset_tag", ""), "asset_id": existing.get("id", "")}
    return {"exists": False}


# ═══════════════════════════════════════════════════════════════════════════
# FEATURE 3: ASSET DISPOSAL / WRITE-OFF
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/assets/{asset_id}/dispose")
async def dispose_asset(asset_id: str, data: AssetDispose, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    asset = await _get_asset_for_user(asset_id, current_user)
    if asset.get("status") == "disposed":
        raise HTTPException(status_code=400, detail="Asset is already disposed")
    update = {
        "status": "disposed",
        "disposal_date": data.disposal_date,
        "disposal_method": data.disposal_method,
        "disposal_notes": data.disposal_notes,
        "sale_proceeds": data.sale_proceeds,
    }
    await db.assets.update_one({"id": asset_id}, {"$set": update})
    history = AssetHistory(
        asset_id=asset_id, action="disposed",
        performed_by=current_user.id,
        notes=f"Disposed via {data.disposal_method}. Sale proceeds: {data.sale_proceeds}"
    )
    await db.asset_history.insert_one(history.model_dump())
    mailer.run_in_background(notifications.notify_asset_disposed(db, asset_id, current_user.name, current_user.id))
    updated = await db.assets.find_one({"id": asset_id}, {"_id": 0})
    return Asset(**updated)


# ═══════════════════════════════════════════════════════════════════════════
# FEATURE 2: ASSET DOCUMENT ATTACHMENTS
# ═══════════════════════════════════════════════════════════════════════════

ALLOWED_DOC_TYPES = {"application/pdf", "application/msword",
                     "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                     "image/jpeg", "image/png", "application/vnd.ms-excel",
                     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}

@api_router.post("/assets/{asset_id}/documents")
async def upload_asset_document(
    asset_id: str,
    document_type: str = "other",
    notes: str = "",
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user_hybrid)
):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    asset = await _get_asset_for_user(asset_id, current_user)
    if file.content_type not in ALLOWED_DOC_TYPES:
        raise HTTPException(status_code=400, detail="Unsupported file type. Allowed: PDF, Word, Excel, JPEG, PNG")
    content = await file.read()
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File must be under 10MB")
    import base64
    b64 = base64.b64encode(content).decode()
    doc = AssetDocument(
        asset_id=asset_id,
        tenant_id=asset["tenant_id"],
        document_type=document_type,
        filename=file.filename or "document",
        file_data=f"data:{file.content_type};base64,{b64}",
        file_content_type=file.content_type,
        file_size=len(content),
        uploaded_by=current_user.id,
        notes=notes
    )
    await db.asset_documents.insert_one(doc.model_dump())
    return {"message": "Document uploaded", "id": doc.id, "filename": doc.filename, "document_type": doc.document_type}


@api_router.get("/assets/{asset_id}/documents")
async def get_asset_documents(asset_id: str, current_user: User = Depends(get_current_user_hybrid)):
    await _get_asset_for_user(asset_id, current_user)
    docs = await db.asset_documents.find({"asset_id": asset_id}, {"_id": 0, "file_data": 0}).to_list(100)
    return docs


@api_router.get("/assets/{asset_id}/documents/{doc_id}/download")
async def download_asset_document(asset_id: str, doc_id: str, current_user: User = Depends(get_current_user_hybrid)):
    await _get_asset_for_user(asset_id, current_user)
    doc = await db.asset_documents.find_one({"id": doc_id, "asset_id": asset_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    import base64
    data_url = doc["file_data"]
    _, b64_data = data_url.split(",", 1)
    file_bytes = base64.b64decode(b64_data)
    from fastapi.responses import Response as FastAPIResponse
    return FastAPIResponse(
        content=file_bytes,
        media_type=doc["file_content_type"],
        headers={"Content-Disposition": f'attachment; filename="{doc["filename"]}"'}
    )


@api_router.delete("/assets/{asset_id}/documents/{doc_id}")
async def delete_asset_document(asset_id: str, doc_id: str, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    await _get_asset_for_user(asset_id, current_user)
    result = await db.asset_documents.delete_one({"id": doc_id, "asset_id": asset_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Document not found")
    return {"message": "Document deleted"}


# ═══════════════════════════════════════════════════════════════════════════
# FEATURE 8: AMC CONTRACT TRACKING
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/assets/{asset_id}/amc")
async def create_amc_contract(asset_id: str, data: AMCContractCreate, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    asset = await _get_asset_for_user(asset_id, current_user)
    contract = AMCContract(asset_id=asset_id, tenant_id=asset["tenant_id"], **data.model_dump())
    await db.amc_contracts.insert_one(contract.model_dump())
    return contract


@api_router.get("/assets/{asset_id}/amc")
async def get_amc_contracts(asset_id: str, current_user: User = Depends(get_current_user_hybrid)):
    await _get_asset_for_user(asset_id, current_user)
    contracts = await db.amc_contracts.find({"asset_id": asset_id}, {"_id": 0}).to_list(50)
    return contracts


@api_router.patch("/amc/{contract_id}")
async def update_amc_contract(contract_id: str, data: AMCContractUpdate, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    update_data = data.model_dump(exclude_unset=True)
    scope = {"id": contract_id}
    if current_user.role != UserRole.SUPER_ADMIN:
        scope["tenant_id"] = current_user.tenant_id
    result = await db.amc_contracts.update_one(scope, {"$set": update_data})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="AMC contract not found")
    return await db.amc_contracts.find_one({"id": contract_id}, {"_id": 0})


@api_router.delete("/amc/{contract_id}")
async def delete_amc_contract(contract_id: str, current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    scope = {"id": contract_id}
    if current_user.role != UserRole.SUPER_ADMIN:
        scope["tenant_id"] = current_user.tenant_id
    result = await db.amc_contracts.delete_one(scope)
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="AMC contract not found")
    return {"message": "AMC contract deleted"}


# ═══════════════════════════════════════════════════════════════════════════
# FEATURE 6: EXCEL (.xlsx) EXPORT
# ═══════════════════════════════════════════════════════════════════════════

@api_router.get("/assets/export/xlsx")
async def export_assets_xlsx(current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    query: dict = {"is_deleted": {"$ne": True}}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id
    assets = await db.assets.find(query, {"_id": 0, "photo_url": 0}).to_list(5000)
    products_raw = await db.products.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(2000)
    products_map = {p["id"]: p["name"] for p in products_raw}

    import openpyxl
    import io
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Assets"

    headers = [
        "Asset Tag", "Product", "Serial Number", "Status", "Location",
        "Assigned To", "Purchase Date", "Purchase Price", "Current Value",
        "Depreciation Method", "Depreciation Rate (%)", "Warranty End Date",
        "Is Leased", "Lessor Name", "Lease End Date", "Monthly Payment",
        "Disposal Date", "Disposal Method", "Sale Proceeds",
        "Is Demo", "Created At"
    ]
    ws.append(headers)
    header_fill = PatternFill(start_color="4F46E5", end_color="4F46E5", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")

    for a in assets:
        ws.append([
            a.get("asset_tag", ""),
            products_map.get(a.get("product_id", ""), "Unknown"),
            a.get("serial_number", ""),
            a.get("status", ""),
            a.get("location", ""),
            a.get("assigned_to", ""),
            a.get("purchase_date", "")[:10] if a.get("purchase_date") else "",
            a.get("purchase_price", 0),
            a.get("current_value", 0),
            a.get("depreciation_method", ""),
            a.get("depreciation_rate", 0),
            a.get("warranty_end_date", "")[:10] if a.get("warranty_end_date") else "",
            "Yes" if a.get("is_leased") else "No",
            a.get("lessor_name", ""),
            a.get("lease_end_date", "")[:10] if a.get("lease_end_date") else "",
            a.get("monthly_lease_payment", 0),
            a.get("disposal_date", "")[:10] if a.get("disposal_date") else "",
            a.get("disposal_method", ""),
            a.get("sale_proceeds", 0),
            "Yes" if a.get("is_demo") else "No",
            a.get("created_at", "")[:10] if a.get("created_at") else "",
        ])

    for col in ws.columns:
        max_len = max((len(str(cell.value or "")) for cell in col), default=10)
        ws.column_dimensions[col[0].column_letter].width = min(max_len + 2, 40)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    filename = f"assets_export_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


# ═══════════════════════════════════════════════════════════════════════════
# DEMO DATA SEEDING
# ═══════════════════════════════════════════════════════════════════════════

async def seed_tenant_demo_data(tenant_id: str, admin_user_id: str) -> int:
    """Seed comprehensive demo data for a new tenant. Tracks all seeded IDs in demo_data_registry."""
    now = datetime.now(timezone.utc)
    registry_entries = []

    def reg(collection: str, item_id: str):
        registry_entries.append({
            "tenant_id": tenant_id, "collection": collection,
            "item_id": item_id, "created_at": now.isoformat()
        })

    # Department
    dept_id = str(uuid.uuid4())
    await db.departments.insert_one({
        "id": dept_id, "name": "IT Department", "description": "Sample IT department for demo",
        "tenant_id": tenant_id, "budget": 500000.0, "created_at": now.isoformat()
    })
    reg("departments", dept_id)

    # Location
    loc_id = str(uuid.uuid4())
    await db.locations.insert_one({
        "id": loc_id, "name": "Head Office", "building": "Tower A",
        "floor": "3rd Floor", "room": "IT Lab", "tenant_id": tenant_id,
        "created_at": now.isoformat()
    })
    reg("locations", loc_id)

    # Vendors
    v1_id, v2_id = str(uuid.uuid4()), str(uuid.uuid4())
    await db.vendors.insert_many([
        {"id": v1_id, "name": "TechSource India", "contact_name": "Raj Kumar",
         "email": "raj@techsource.in", "phone": "+91-98765-43210",
         "category": "Hardware", "tenant_id": tenant_id,
         "notes": "Primary hardware supplier", "website": "https://techsource.in",
         "created_at": now.isoformat()},
        {"id": v2_id, "name": "SoftSolutions Ltd", "contact_name": "Priya Sharma",
         "email": "priya@softsolutions.com", "phone": "+91-98123-45678",
         "category": "Software", "tenant_id": tenant_id,
         "notes": "Software licensing partner", "website": "https://softsolutions.com",
         "created_at": now.isoformat()},
    ])
    reg("vendors", v1_id)
    reg("vendors", v2_id)

    # Products
    p_laptop_id = str(uuid.uuid4())
    p_monitor_id = str(uuid.uuid4())
    p_mouse_id = str(uuid.uuid4())
    await db.products.insert_many([
        {"id": p_laptop_id, "name": "Dell Latitude 5540", "category": "Laptop",
         "description": "Business laptop - 13th Gen Intel Core i5, 16GB RAM, 512GB SSD",
         "specs": {"processor": "Intel Core i5-1335U", "ram": "16GB", "storage": "512GB SSD", "display": "15.6 FHD"},
         "image_url": "", "stock": 5, "price": 85000.0, "tenant_id": tenant_id, "created_at": now.isoformat()},
        {"id": p_monitor_id, "name": "Samsung 24 Monitor", "category": "Monitor",
         "description": "24-inch Full HD IPS monitor with HDMI and VGA ports",
         "specs": {"size": "24 inch", "resolution": "1920x1080", "panel": "IPS"},
         "image_url": "", "stock": 8, "price": 18000.0, "tenant_id": tenant_id, "created_at": now.isoformat()},
        {"id": p_mouse_id, "name": "Logitech MX Master 3", "category": "Peripheral",
         "description": "Advanced wireless mouse with ergonomic design",
         "specs": {"connectivity": "Bluetooth + USB", "battery": "Rechargeable"},
         "image_url": "", "stock": 15, "price": 4500.0, "tenant_id": tenant_id, "created_at": now.isoformat()},
    ])
    reg("products", p_laptop_id)
    reg("products", p_monitor_id)
    reg("products", p_mouse_id)

    # Date helpers
    d180 = (now - timedelta(days=180)).isoformat()
    d365 = (now - timedelta(days=365)).isoformat()
    d730 = (now - timedelta(days=730)).isoformat()
    d90  = (now - timedelta(days=90)).isoformat()
    d30  = (now - timedelta(days=30)).isoformat()
    w365 = (now + timedelta(days=365)).isoformat()
    w540 = (now + timedelta(days=540)).isoformat()
    w1065 = (now + timedelta(days=1065)).isoformat()
    w275 = (now + timedelta(days=275)).isoformat()
    w180 = (now + timedelta(days=180)).isoformat()
    expired_w = (now - timedelta(days=365)).isoformat()

    def _base():
        return {
            "checked_out_to": None, "checkout_date": None,
            "expected_return_date": None, "actual_return_date": None,
            "is_leased": False, "lessor_name": "",
            "lease_start_date": None, "lease_end_date": None, "monthly_lease_payment": 0.0,
            "disposal_date": None, "disposal_method": "", "disposal_notes": "", "sale_proceeds": 0.0,
            "is_deleted": False, "department_id": dept_id,
        }

    assets = [
        {**_base(), "id": str(uuid.uuid4()), "asset_tag": "ASSET-001",
         "product_id": p_laptop_id, "serial_number": "DELL-SN-001234",
         "tenant_id": tenant_id, "status": "assigned",
         "assigned_to": admin_user_id, "assigned_date": d180,
         "location": "Head Office", "purchase_date": d365,
         "warranty_start_date": d365, "warranty_end_date": w365,
         "warranty_provider": "Dell India", "purchase_price": 85000.0,
         "depreciation_method": "straight_line", "depreciation_rate": 20.0,
         "salvage_value": 5000.0, "current_value": 72000.0,
         "is_demo": True, "expiry_date": None, "created_at": d365},
        {**_base(), "id": str(uuid.uuid4()), "asset_tag": "ASSET-002",
         "product_id": p_monitor_id, "serial_number": "SAM-MON-88421",
         "tenant_id": tenant_id, "status": "available",
         "assigned_to": None, "assigned_date": None,
         "location": "IT Lab", "purchase_date": d180,
         "warranty_start_date": d180, "warranty_end_date": w540,
         "warranty_provider": "Samsung India", "purchase_price": 18000.0,
         "depreciation_method": "straight_line", "depreciation_rate": 20.0,
         "salvage_value": 1000.0, "current_value": 15500.0,
         "is_demo": True, "expiry_date": None, "created_at": d180},
        {**_base(), "id": str(uuid.uuid4()), "asset_tag": "ASSET-003",
         "product_id": p_laptop_id, "serial_number": "DELL-SN-005678",
         "tenant_id": tenant_id, "status": "under_maintenance",
         "assigned_to": None, "assigned_date": None,
         "location": "Service Center", "purchase_date": d730,
         "warranty_start_date": d730, "warranty_end_date": expired_w,
         "warranty_provider": "Dell India", "purchase_price": 78000.0,
         "depreciation_method": "straight_line", "depreciation_rate": 20.0,
         "salvage_value": 5000.0, "current_value": 46800.0,
         "is_demo": True, "expiry_date": None, "created_at": d730},
        {**_base(), "id": str(uuid.uuid4()), "asset_tag": "ASSET-004",
         "product_id": p_mouse_id, "serial_number": "LOG-MX3-99012",
         "tenant_id": tenant_id, "status": "available",
         "assigned_to": None, "assigned_date": None,
         "location": "Storage Room", "purchase_date": d90,
         "warranty_start_date": d90, "warranty_end_date": w275,
         "warranty_provider": "Logitech", "purchase_price": 4500.0,
         "depreciation_method": "straight_line", "depreciation_rate": 25.0,
         "salvage_value": 200.0, "current_value": 4192.0,
         "is_demo": True, "expiry_date": None, "created_at": d90},
        {**_base(), "id": str(uuid.uuid4()), "asset_tag": "ASSET-005",
         "product_id": p_laptop_id, "serial_number": "DELL-SN-007890",
         "tenant_id": tenant_id, "status": "available",
         "assigned_to": None, "assigned_date": None,
         "location": "Head Office", "purchase_date": d30,
         "warranty_start_date": d30, "warranty_end_date": w1065,
         "warranty_provider": "Dell India", "purchase_price": 92000.0,
         "depreciation_method": "straight_line", "depreciation_rate": 20.0,
         "salvage_value": 5000.0, "current_value": 91500.0,
         "is_demo": True, "expiry_date": None, "created_at": d30},
    ]
    await db.assets.insert_many(assets)
    for a in assets:
        reg("assets", a["id"])

    # Tickets
    t_count = await db.tickets.count_documents({"tenant_id": tenant_id})
    tickets = [
        {"id": str(uuid.uuid4()),
         "ticket_number": f"TKT-{str(t_count + 1001).zfill(4)}",
         "tenant_id": tenant_id, "created_by": admin_user_id, "assigned_to": None,
         "title": "Laptop screen flickering on ASSET-001",
         "description": "The screen on the assigned Dell Latitude is flickering intermittently during video calls.",
         "priority": "high", "status": "open", "category": "hardware",
         "created_at": (now - timedelta(days=2)).isoformat(),
         "updated_at": (now - timedelta(days=2)).isoformat()},
        {"id": str(uuid.uuid4()),
         "ticket_number": f"TKT-{str(t_count + 1002).zfill(4)}",
         "tenant_id": tenant_id, "created_by": admin_user_id, "assigned_to": None,
         "title": "VPN not connecting from home office",
         "description": "Unable to connect to company VPN from home. Error: Authentication failed.",
         "priority": "medium", "status": "in_progress", "category": "network",
         "created_at": (now - timedelta(days=5)).isoformat(),
         "updated_at": (now - timedelta(days=1)).isoformat()},
        {"id": str(uuid.uuid4()),
         "ticket_number": f"TKT-{str(t_count + 1003).zfill(4)}",
         "tenant_id": tenant_id, "created_by": admin_user_id, "assigned_to": None,
         "title": "Printer offline on 2nd floor",
         "description": "HP LaserJet printer showing offline. Multiple users unable to print.",
         "priority": "low", "status": "resolved", "category": "hardware",
         "created_at": (now - timedelta(days=10)).isoformat(),
         "updated_at": (now - timedelta(days=7)).isoformat()},
    ]
    await db.tickets.insert_many(tickets)
    for t in tickets:
        reg("tickets", t["id"])

    # Licenses
    lic1_id = str(uuid.uuid4())
    lic2_id = str(uuid.uuid4())
    await db.licenses.insert_many([
        {"id": lic1_id, "name": "Microsoft 365 Business", "vendor": "Microsoft",
         "license_key": "XXXXX-XXXXX-XXXXX-XXXXX-XXXXX",
         "seats_total": 25, "seats_used": 18,
         "purchase_date": d365, "expiry_date": w365,
         "cost": 85000.0, "license_type": "subscription",
         "tenant_id": tenant_id, "notes": "Annual subscription for office productivity",
         "created_at": d365},
        {"id": lic2_id, "name": "Adobe Creative Cloud", "vendor": "Adobe",
         "license_key": "ADOBE-CC-DEMO-2024",
         "seats_total": 5, "seats_used": 3,
         "purchase_date": d180, "expiry_date": w180,
         "cost": 32000.0, "license_type": "subscription",
         "tenant_id": tenant_id, "notes": "Creative Cloud for design team",
         "created_at": d180},
    ])
    reg("licenses", lic1_id)
    reg("licenses", lic2_id)

    # Order
    ord_id = str(uuid.uuid4())
    await db.orders.insert_one({
        "id": ord_id, "tenant_id": tenant_id, "user_id": admin_user_id,
        "product_id": p_laptop_id, "quantity": 2,
        "delivery_notes": "Deliver to IT Lab, Tower A",
        "status": "pending", "approval_stage": None,
        "checker_approved_by": None, "checker_approved_date": None,
        "approver_approved_by": None, "approver_approved_date": None,
        "approved_by": None, "approval_date": None,
        "rejection_reason": "",
        "created_at": (now - timedelta(days=3)).isoformat()
    })
    reg("orders", ord_id)

    if registry_entries:
        await db.demo_data_registry.insert_many(registry_entries)

    return len(registry_entries)


@api_router.get("/demo-data/status")
async def get_demo_data_status(current_user: User = Depends(get_current_user_hybrid)):
    tenant_id = current_user.tenant_id
    if not tenant_id:
        return {"has_demo_data": False, "count": 0}
    count = await db.demo_data_registry.count_documents({"tenant_id": tenant_id})
    return {"has_demo_data": count > 0, "count": count}


@api_router.post("/demo-data/seed")
async def reseed_demo_data(current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="No tenant associated with your account")
    existing = await db.demo_data_registry.count_documents({"tenant_id": current_user.tenant_id})
    if existing > 0:
        raise HTTPException(status_code=400, detail="Demo data already exists. Delete it first before re-seeding.")
    count = await seed_tenant_demo_data(current_user.tenant_id, current_user.id)
    return {"message": "Demo data seeded successfully", "items_created": count}


@api_router.delete("/demo-data")
async def delete_demo_data(current_user: User = Depends(get_current_user_hybrid)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    tenant_id = current_user.tenant_id
    if not tenant_id:
        raise HTTPException(status_code=400, detail="No tenant associated with your account")
    registry = await db.demo_data_registry.find({"tenant_id": tenant_id}, {"_id": 0}).to_list(2000)
    by_collection: dict = {}
    for entry in registry:
        col = entry["collection"]
        by_collection.setdefault(col, []).append(entry["item_id"])
    deleted_count = 0
    for collection_name, ids in by_collection.items():
        result = await db[collection_name].delete_many({"id": {"$in": ids}})
        deleted_count += result.deleted_count
    await db.demo_data_registry.delete_many({"tenant_id": tenant_id})
    await write_audit_log(current_user.id, "delete", "demo_data", tenant_id, f"Cleared {deleted_count} demo items", tenant_id=tenant_id)
    return {"message": "Demo data cleared successfully", "items_deleted": deleted_count}


# ═══════════════════════════════════════════════════════════════════════════
# BULK ASSET IMPORT (CSV / Excel)
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/assets/import")
async def import_assets(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user)
):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN, UserRole.ASSET_MANAGER]:
        raise HTTPException(status_code=403, detail="Access denied")
    tenant_id = current_user.tenant_id or "default"
    content = await file.read()
    rows = []
    filename = (file.filename or "").lower()
    try:
        if filename.endswith(".csv"):
            import io, csv as csv_module
            text = content.decode("utf-8-sig", errors="replace")
            reader = csv_module.DictReader(io.StringIO(text))
            rows = list(reader)
        elif filename.endswith(".xlsx") or filename.endswith(".xls"):
            import io, openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True)
            ws = wb.active
            headers = None
            for row in ws.iter_rows(values_only=True):
                if headers is None:
                    headers = [str(h).strip() if h is not None else "" for h in row]
                    continue
                rows.append(dict(zip(headers, [str(c).strip() if c is not None else "" for c in row])))
        else:
            raise HTTPException(status_code=400, detail="Only .csv and .xlsx files are supported")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to parse file: {str(e)}")

    # Pre-load products for name lookup — super_admin sees all tenants' products
    if current_user.role == UserRole.SUPER_ADMIN:
        products_list = await db.products.find({"is_deleted": {"$ne": True}}, {"_id": 0, "id": 1, "name": 1, "tenant_id": 1}).to_list(5000)
    else:
        products_list = await db.products.find(
            {"$or": [{"tenant_id": tenant_id}, {"tenant_id": None}, {"tenant_id": ""}], "is_deleted": {"$ne": True}},
            {"_id": 0, "id": 1, "name": 1, "tenant_id": 1}).to_list(2000)
    # own products win over a global product with the same name
    product_map = {}
    for p in sorted(products_list, key=lambda x: 0 if x.get("tenant_id") == tenant_id else 1, reverse=True):
        product_map[p["name"].strip().lower()] = p["id"]
    visible_product_ids = {p["id"] for p in products_list}
    # Optional assigned_to_email column: assign on import without notifying (bulk onboarding of existing holdings)
    tenant_users = await db.users.find({"tenant_id": tenant_id}, {"_id": 0, "id": 1, "email": 1}).to_list(10000)
    user_by_email = {(u.get("email") or "").strip().lower(): u["id"] for u in tenant_users if u.get("email")}

    created, skipped, assigned, warnings = 0, [], 0, []
    for i, row in enumerate(rows, start=2):
        asset_tag = str(row.get("asset_tag") or row.get("Asset Tag") or "").strip()
        serial_number = str(row.get("serial_number") or row.get("Serial Number") or "").strip()
        if not asset_tag or not serial_number:
            skipped.append(f"Row {i}: missing asset_tag or serial_number")
            continue
        # Resolve product_id — accept many common column name variations
        product_id = str(
            row.get("product_id") or row.get("Product ID") or row.get("ProductID") or ""
        ).strip()
        if not product_id:
            pname = str(
                row.get("product_name") or row.get("Product Name") or
                row.get("product") or row.get("Product") or
                row.get("ProductName") or ""
            ).strip().lower()
            product_id = product_map.get(pname, "")
        if not product_id:
            skipped.append(f"Row {i}: product '{pname}' not found — check product_name matches your product catalog")
            continue
        if current_user.role != UserRole.SUPER_ADMIN and product_id not in visible_product_ids:
            skipped.append(f"Row {i}: product_id {product_id} is not in your catalog")
            continue
        # Check duplicate serial (case-insensitive, ignoring deleted assets)
        existing = await db.assets.find_one({"serial_number": {"$regex": f"^{re.escape(serial_number)}$", "$options": "i"},
                                             "tenant_id": tenant_id, "is_deleted": {"$ne": True}})
        if existing:
            skipped.append(f"Row {i}: serial {serial_number} already exists")
            continue
        row_dept = str(row.get("department_id") or "").strip() or None
        if row_dept:
            d = await db.departments.find_one({"id": row_dept}, {"_id": 0, "tenant_id": 1})
            if not d or d.get("tenant_id") != tenant_id:
                skipped.append(f"Row {i}: department_id {row_dept} not found in your organization")
                continue
        def _float(v):
            try: return float(v)
            except: return 0.0
        asset = Asset(
            asset_tag=asset_tag,
            product_id=product_id,
            serial_number=serial_number,
            tenant_id=tenant_id,
            location=str(row.get("location") or row.get("Location") or "").strip(),
            purchase_date=str(row.get("purchase_date") or row.get("Purchase Date") or "").strip() or None,
            warranty_start_date=str(row.get("warranty_start_date") or "").strip() or None,
            warranty_end_date=str(row.get("warranty_end_date") or row.get("Warranty End Date") or "").strip() or None,
            warranty_provider=str(row.get("warranty_provider") or row.get("Warranty Provider") or "").strip(),
            purchase_price=_float(row.get("purchase_price") or row.get("Purchase Price") or 0),
            department_id=str(row.get("department_id") or "").strip() or None,
            grade=str(row.get("grade") or row.get("Grade") or "").strip()[:20],
            description=str(row.get("description") or row.get("Description") or "").strip()[:2000],
            remarks=str(row.get("remarks") or row.get("Remarks") or "").strip()[:2000],
        )
        holder_email = str(row.get("assigned_to_email") or row.get("Assigned To Email") or "").strip().lower()
        holder_id = user_by_email.get(holder_email) if holder_email else None
        if holder_email and not holder_id:
            warnings.append(f"Row {i}: no user {holder_email} in this organization, imported as available")
        if holder_id:
            asset.assigned_to = holder_id
            asset.assigned_date = str(row.get("assigned_date") or "").strip() or datetime.now(timezone.utc).isoformat()
            asset.status = AssetStatus.ASSIGNED
        await db.assets.insert_one(asset.model_dump())
        created += 1
        if holder_id:
            # No email on purpose: these are existing holdings being recorded, not new hand-overs
            await _record_history(asset.id, "assigned", current_user.id, "Assigned on import", to_user_id=holder_id)
            assigned += 1

    await write_audit_log(current_user.id, "bulk_create", "asset", "import",
                          f"Imported {created} assets ({assigned} assigned, no notifications sent)", tenant_id=tenant_id)
    return {"created": created, "assigned": assigned, "skipped": len(skipped), "errors": skipped, "warnings": warnings}


@api_router.get("/assets/import/template")
async def download_import_template(current_user: User = Depends(get_current_user)):
    """Return a CSV template for bulk asset import."""
    import io, csv as csv_module
    output = io.StringIO()
    writer = csv_module.writer(output)
    writer.writerow(["asset_tag", "serial_number", "product_name", "location", "purchase_date",
                     "warranty_end_date", "warranty_provider", "purchase_price",
                     "grade", "description", "remarks"])
    writer.writerow(["AST-001", "SN-123456", "Dell Laptop", "Head Office", "2024-01-15",
                     "2027-01-15", "Dell Inc", "75000",
                     "A", "14-inch i7 with charger", "Screen has a light scratch"])
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=asset_import_template.csv"}
    )


# ═══════════════════════════════════════════════════════════════════════════
# USER INVITATION SYSTEM
# ═══════════════════════════════════════════════════════════════════════════

@api_router.post("/auth/invite")
async def create_invite(invite_data: InviteCreate, current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    # For non-super-admin, force their own tenant
    tenant_id = invite_data.tenant_id if current_user.role == UserRole.SUPER_ADMIN else current_user.tenant_id
    try:
        invite_role = UserRole(invite_data.role)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid role")
    if invite_role == UserRole.SUPER_ADMIN and current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Access denied")
    # Check if user with this email already exists
    existing_user = await db.users.find_one({"email": invite_data.email.lower()})
    if existing_user:
        raise HTTPException(status_code=400, detail="A user with this email already exists")
    # Catch typos like "ivaluindia.com" up front: a mail provider accepts mail for a dead domain and it silently vanishes
    if not await mailer.email_domain_exists(invite_data.email):
        domain = invite_data.email.rsplit("@", 1)[-1]
        raise HTTPException(status_code=400, detail=f"The domain '{domain}' does not exist. Please check the email address for a typo.")
    # Invalidate any existing pending invites for this email
    await db.invite_tokens.delete_many({"email": invite_data.email.lower(), "accepted": False})
    invite = InviteToken(
        email=invite_data.email.lower(),
        role=invite_role.value,
        tenant_id=tenant_id,
        invited_by=current_user.id
    )
    await db.invite_tokens.insert_one(invite.model_dump())
    # Send invite email
    invite_link = f"{FRONTEND_URL}/invite/{invite.token}"
    subject, invite_html, invite_text = email_templates.invite(current_user.name, invite_data.role.replace('_', ' ').title(), invite_link)
    email_sent = await mailer.send_mail(to=invite.email, subject=subject, html=invite_html, text=invite_text, tenant_id=tenant_id)
    response = {"message": "Invitation created", "token": invite.token, "invite_link": invite_link, "email_sent": email_sent}
    if not email_sent:
        response["message"] = "Invitation created, but the email could not be sent. Share the invite link manually."
    return response


@api_router.post("/auth/invites/{invite_id}/resend")
async def resend_invite(invite_id: str, current_user: User = Depends(get_current_user)):
    """Re-send the invitation email for a pending invite (and extend it if it has expired)."""
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    query: dict = {"id": invite_id, "accepted": False}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id
    invite = await db.invite_tokens.find_one(query, {"_id": 0})
    if not invite:
        raise HTTPException(status_code=404, detail="Invitation not found")
    if datetime.fromisoformat(invite["expires_at"]) < datetime.now(timezone.utc):
        invite["expires_at"] = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
        await db.invite_tokens.update_one({"id": invite_id}, {"$set": {"expires_at": invite["expires_at"]}})
    invite_link = f"{FRONTEND_URL}/invite/{invite['token']}"
    subject, html_body, text_body = email_templates.invite(current_user.name, invite["role"].replace('_', ' ').title(), invite_link)
    email_sent = await mailer.send_mail(to=invite["email"], subject=subject, html=html_body, text=text_body, tenant_id=invite.get("tenant_id"))
    return {"email_sent": email_sent, "invite_link": invite_link,
            "message": "Invitation email sent" if email_sent else "The email could not be sent. Share the invite link manually."}


@api_router.get("/auth/invite/{token}")
async def get_invite(token: str):
    invite = await db.invite_tokens.find_one({"token": token, "accepted": False}, {"_id": 0})
    if not invite:
        raise HTTPException(status_code=404, detail="Invite not found or already used")
    if datetime.fromisoformat(invite["expires_at"]) < datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="Invite link has expired")
    return {"email": invite["email"], "role": invite["role"], "tenant_id": invite.get("tenant_id")}


@api_router.post("/auth/invite/{token}/accept")
async def accept_invite(token: str, accept_data: InviteAccept):
    invite = await db.invite_tokens.find_one({"token": token, "accepted": False}, {"_id": 0})
    if not invite:
        raise HTTPException(status_code=404, detail="Invite not found or already used")
    if datetime.fromisoformat(invite["expires_at"]) < datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="Invite link has expired")
    if invite.get("tenant_id") and not await db.tenants.find_one({"id": invite["tenant_id"]}, {"_id": 0, "id": 1}):
        raise HTTPException(status_code=410, detail="This organization no longer exists")
    validate_password_strength(accept_data.password)
    # Check email not already taken (race condition guard)
    if await db.users.find_one({"email": invite["email"]}):
        raise HTTPException(status_code=400, detail="Email already registered")
    hashed = pwd_context.hash(accept_data.password)
    user = User(
        email=invite["email"],
        name=accept_data.name,
        role=invite["role"],
        tenant_id=invite.get("tenant_id"),
        status="active"
    )
    # User ignores unknown fields, so the hash must be added to the stored document explicitly
    doc = user.model_dump()
    doc["password_hash"] = hashed
    await db.users.insert_one(doc)
    await db.invite_tokens.update_one({"token": token}, {"$set": {"accepted": True}})
    return {"message": "Account created successfully. You can now log in."}


@api_router.get("/auth/invites")
async def list_invites(current_user: User = Depends(get_current_user)):
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.TENANT_ADMIN]:
        raise HTTPException(status_code=403, detail="Access denied")
    query: dict = {"accepted": False}
    if current_user.role != UserRole.SUPER_ADMIN:
        query["tenant_id"] = current_user.tenant_id
    invites = await db.invite_tokens.find(query, {"_id": 0}).sort("created_at", -1).to_list(200)
    return invites


# Include router
@api_router.get("/assets/{asset_id}", response_model=AssetDetail)
async def get_asset(asset_id: str, current_user: User = Depends(get_current_user)):
    """One asset, with the same visibility rules as the asset list."""
    asset = await db.assets.find_one({"id": asset_id, "is_deleted": {"$ne": True}}, {"_id": 0})
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    if current_user.role != UserRole.SUPER_ADMIN and asset.get("tenant_id") != current_user.tenant_id:
        raise HTTPException(status_code=404, detail="Asset not found")
    if current_user.role == UserRole.EMPLOYEE and asset.get("assigned_to") != current_user.id and asset.get("status") != "available":
        raise HTTPException(status_code=404, detail="Asset not found")
    return AssetDetail(**asset)

app.include_router(api_router)

@app.middleware("http")
async def audit_trail_middleware(request: Request, call_next):
    """Record every successful write in the audit log (unless the endpoint already did)."""
    path, method = request.url.path, request.method
    if method not in _AUDIT_VERBS or not path.startswith("/api/") or path.startswith(_AUDIT_SKIP_PREFIXES):
        return await call_next(request)
    holder = {"done": False, "label": None}
    if method != "POST":
        try:
            pre = _audit_from_path(method, path)
            if pre:
                holder["label"] = await _audit_item_label(pre[1], pre[2])
        except Exception as exc:
            logging.warning(f"Audit label lookup skipped: {exc}")
    token = _audit_written.set(holder)
    try:
        response = await call_next(request)
    finally:
        _audit_written.reset(token)
    if response.status_code < 400 and not holder["done"]:
        try:
            parsed = _audit_from_path(method, path)
            user = await get_current_user_hybrid(request)
            if parsed and user:
                action, resource, resource_id = parsed
                details = f"{action.replace('_', ' ').title()} {resource.replace('_', ' ')}"
                if holder["label"]:
                    details += f": {holder['label']}"
                await db.audit_log.insert_one({
                    "id": str(uuid.uuid4()), "user_id": user.id,
                    "user_name": getattr(user, "name", None) or getattr(user, "email", None),
                    "item_name": holder["label"],
                    "tenant_id": user.tenant_id,
                    "action": action, "resource": resource, "resource_id": resource_id,
                    "details": details,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })
        except Exception as exc:  # never break a request because auditing failed
            logging.warning(f"Audit trail skipped: {exc}")
    return response

# Compress responses over 500 bytes (JSON shrinks roughly 5-10x). Added before CORS so CORS stays the outermost layer.
app.add_middleware(GZipMiddleware, minimum_size=500)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=CORS_ORIGINS,
    allow_origin_regex=r"https://.*\.vercel\.app",
    allow_methods=["*"],
    allow_headers=["*"],
)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Almost every endpoint looks a record up by its own "id" field, and the list pages filter by tenant plus status or
# department. Without these the database reads whole collections to answer each request. Non-unique on purpose: an
# existing duplicate must never stop the server from starting.
_EXTRA_INDEXES = [
    ("assets", [("id", 1)]),
    ("assets", [("tenant_id", 1), ("is_deleted", 1), ("status", 1)]),
    ("assets", [("tenant_id", 1), ("department_id", 1)]),
    ("assets", [("tenant_id", 1), ("product_id", 1)]),
    ("assets", [("tenant_id", 1), ("asset_tag", 1)]),
    ("assets", [("department_id", 1)]),
    ("assets", [("warranty_end_date", 1)]),
    ("users", [("id", 1)]),
    ("products", [("id", 1)]),
    ("orders", [("id", 1)]),
    ("orders", [("tenant_id", 1), ("status", 1)]),
    ("orders", [("tenant_id", 1), ("created_at", -1)]),
    ("tickets", [("id", 1)]),
    ("tickets", [("tenant_id", 1), ("status", 1)]),
    ("tickets", [("tenant_id", 1), ("created_at", -1)]),
    ("tickets", [("assigned_to", 1), ("status", 1)]),
    ("departments", [("id", 1)]),
    ("tenants", [("id", 1)]),
    ("maintenance_schedules", [("tenant_id", 1), ("status", 1)]),
    ("audit_log", [("tenant_id", 1), ("timestamp", -1)]),
    ("stock_audits", [("tenant_id", 1), ("created_at", -1)]),
    ("asset_history", [("asset_id", 1), ("date", 1)]),
]

async def _ensure_extra_indexes():
    """Build the indexes above in the background, so they never delay startup or fail it."""
    async def one(collection, keys):
        try:
            await db[collection].create_index(keys, background=True)
        except Exception as e:
            logger.warning("Index %s %s skipped: %s", collection, keys, e)
    await asyncio.gather(*(one(c, k) for c, k in _EXTRA_INDEXES))
    logger.info("Extra indexes ensured (%d)", len(_EXTRA_INDEXES))

@app.on_event("startup")
async def startup_db_client():
    """Create database indexes for fast queries."""
    await db.users.create_index("email", unique=True, background=True)
    await db.users.create_index("tenant_id", background=True)
    await db.assets.create_index("tenant_id", background=True)
    await db.master_qrs.create_index("tenant_id", background=True)
    await db.assets.create_index("status", background=True)
    await db.assets.create_index("assigned_to", background=True)
    await db.products.create_index("tenant_id", background=True)
    await db.orders.create_index("tenant_id", background=True)
    await db.orders.create_index("status", background=True)
    await db.orders.create_index("user_id", background=True)
    await db.tickets.create_index("tenant_id", background=True)
    await db.tickets.create_index("status", background=True)
    await db.tickets.create_index("created_by", background=True)
    await db.audit_log.create_index("timestamp", background=True)
    await db.departments.create_index("tenant_id", background=True)
    await db.asset_history.create_index("asset_id", background=True)
    await db.qr_logins.create_index("code_hash", unique=True, background=True)
    await db.qr_logins.create_index("expires_at", expireAfterSeconds=3600, background=True)  # purge an hour after expiry
    await db.locations.create_index("tenant_id", background=True)
    await db.vendors.create_index("tenant_id", background=True)
    await db.licenses.create_index("tenant_id", background=True)
    await db.reservations.create_index("tenant_id", background=True)
    await db.reservations.create_index("reserved_by", background=True)
    await db.ticket_comments.create_index("ticket_id", background=True)
    await db.asset_transfers.create_index("tenant_id", background=True)
    await db.custom_fields.create_index("tenant_id", background=True)
    await db.api_keys.create_index("user_id", background=True)
    await db.api_keys.create_index("key", unique=True, background=True)
    await db.invoices.create_index("tenant_id", background=True)
    await db.invoices.create_index("created_at", background=True)
    await db.invoices.create_index("txn_id", background=True)
    await db.asset_documents.create_index("asset_id", background=True)
    await db.amc_contracts.create_index("asset_id", background=True)
    await db.amc_contracts.create_index("tenant_id", background=True)
    await db.demo_data_registry.create_index("tenant_id", background=True)
    await db.invite_tokens.create_index("token", background=True)
    await db.invite_tokens.create_index("email", background=True)
    await seed_default_tiers()
    await db.product_categories.create_index("key", unique=True, background=True)
    await seed_product_categories()
    await db.product_backup_items.create_index("snapshot_id", background=True)
    await db.expiry_alerts_sent.create_index("key", unique=True, background=True)
    await db.canned_replies.create_index("tenant_id", background=True)
    await _backfill_ticket_sla()
    asyncio.create_task(_backfill_previous_owner())
    asyncio.create_task(_ensure_extra_indexes())
    asyncio.create_task(run_nightly_product_backup())
    # Patch prices onto existing tiers that pre-date the price_monthly field
    tier_prices = {"tier-free": 0.0, "tier-pro": 999.0, "tier-enterprise": 2999.0}
    for tier_id, price in tier_prices.items():
        await db.subscription_tiers.update_one(
            {"id": tier_id, "price_monthly": {"$exists": False}},
            {"$set": {"price_monthly": price, "currency": "INR"}}
        )
    asyncio.create_task(run_scheduled_alerts())
    logger.info("Database indexes created, default tiers seeded, and alert scheduler started.")

@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=True)