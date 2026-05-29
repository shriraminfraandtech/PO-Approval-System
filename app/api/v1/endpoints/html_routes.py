"""
HTML Routes — serves Jinja2 templates for the browser UI.
"""
from datetime import timedelta, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, func, desc
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.session import get_session
from app.models.models import (
    User, PurchaseOrder, POStatus, UserRole,
    Vendor, Department, Project
)
from app.api.v1.deps import verify_password, create_access_token

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory="app/templates")


# ── Auth helper ───────────────────────────────────────────────────────────────

async def get_user_from_cookie(request: Request, session: AsyncSession) -> User | None:
    token = request.cookies.get("access_token")
    if not token:
        return None
    try:
        from jose import jwt
        from app.core.config import settings
        payload = jwt.decode(token, settings.JWT_SECRET,
                             algorithms=[settings.JWT_ALGORITHM])
        user_id = payload.get("sub")
        if not user_id:
            return None
        result = await session.execute(select(User).where(User.id == user_id))
        return result.scalar_one_or_none()
    except Exception:
        return None


def to_login():
    return RedirectResponse("/login", status_code=302)


# ── Login ─────────────────────────────────────────────────────────────────────

@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse("login.html", {"request": request})


@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    session: AsyncSession = Depends(get_session),
):
    result = await session.execute(select(User).where(User.email == username))
    user = result.scalar_one_or_none()

    if not user or not verify_password(password, user.hashed_password):
        return templates.TemplateResponse("login.html", {
            "request": request,
            "error": "Incorrect email or password"
        }, status_code=401)

    token = create_access_token(str(user.id), timedelta(hours=8))
    resp = RedirectResponse("/dashboard", status_code=302)
    resp.set_cookie("access_token", token, httponly=True, max_age=28800)
    return resp


@router.get("/logout")
async def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie("access_token")
    return resp


@router.get("/", response_class=HTMLResponse)
async def root(request: Request, session: AsyncSession = Depends(get_session)):
    user = await get_user_from_cookie(request, session)
    if not user:
        return to_login()
    return RedirectResponse("/dashboard", status_code=302)


# ── Dashboard ─────────────────────────────────────────────────────────────────

@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, session: AsyncSession = Depends(get_session)):
    user = await get_user_from_cookie(request, session)
    if not user:
        return to_login()

    now = datetime.utcnow()

    # ── Recent POs ────────────────────────────────────────────────────────────
    r = await session.execute(
        select(PurchaseOrder)
        .options(
            selectinload(PurchaseOrder.requester),
            selectinload(PurchaseOrder.vendor),
        )
        .order_by(desc(PurchaseOrder.created_at))
        .limit(8)
    )
    recent_pos_db = r.scalars().all()

    # ── Pending statuses for this role ────────────────────────────────────────
    pending_statuses = {
        UserRole.L1_APPROVER: [POStatus.SUBMITTED],
        UserRole.L2_APPROVER: [POStatus.L1_APPROVED],
        UserRole.L3_APPROVER: [POStatus.L2_APPROVED],
        UserRole.L4_APPROVER: [POStatus.L3_APPROVED],
        UserRole.ADMIN:       [POStatus.SUBMITTED, POStatus.L1_APPROVED,
                               POStatus.L2_APPROVED, POStatus.L3_APPROVED],
    }.get(user.role, [])

    # ── Pending approvals ─────────────────────────────────────────────────────
    if pending_statuses:
        p = await session.execute(
            select(PurchaseOrder)
            .options(selectinload(PurchaseOrder.vendor))
            .where(PurchaseOrder.status.in_(pending_statuses))
            .order_by(desc(PurchaseOrder.created_at))
            .limit(10)
        )
        pending_db = p.scalars().all()
    else:
        pending_db = []

    # ── Stats ─────────────────────────────────────────────────────────────────
    r1 = await session.execute(
        select(func.count(PurchaseOrder.id)).where(
            PurchaseOrder.requester_id == user.id,
            PurchaseOrder.status.not_in([
                POStatus.APPROVED, POStatus.REJECTED,
                POStatus.CANCELLED, POStatus.CLOSED
            ])
        )
    )
    my_open = r1.scalar_one() or 0

    r2 = await session.execute(
        select(func.count(PurchaseOrder.id)).where(
            PurchaseOrder.status == POStatus.APPROVED,
            func.extract("month", PurchaseOrder.approved_at) == now.month,
            func.extract("year",  PurchaseOrder.approved_at) == now.year,
        )
    )
    approved_month = r2.scalar_one() or 0

    r3 = await session.execute(
        select(func.count(PurchaseOrder.id)).where(
            PurchaseOrder.status == POStatus.REJECTED,
            func.extract("month", PurchaseOrder.rejected_at) == now.month,
            func.extract("year",  PurchaseOrder.rejected_at) == now.year,
        )
    )
    rejected_month = r3.scalar_one() or 0

    # ── Build simple dicts for templates ─────────────────────────────────────
    def po_dict(po, with_requester=False):
        d = {
            "id":           str(po.id),
            "po_number":    po.po_number,
            "status":       po.status.value,
            "priority":     po.priority.value,
            "po_category":  po.po_category,
            "total_amount": float(po.total_amount),
            "created_at":   po.created_at,
            "required_by":  po.required_by,
            "current_level":po.current_level,
            "vendor_name":  po.vendor.name if po.vendor else "—",
            "requester_id": str(po.requester_id),
        }
        if with_requester:
            d["requester_name"] = po.requester.full_name if po.requester else "—"
        return d

    stats = {
        "pending_my_action":   len(pending_db),
        "my_open_pos":         my_open,
        "approved_this_month": approved_month,
        "rejected_this_month": rejected_month,
    }

    return templates.TemplateResponse("dashboard.html", {
        "request":          request,
        "current_user":     user,
        "active_page":      "dashboard",
        "pending_count":    len(pending_db),
        "stats":            stats,
        "recent_pos":       [po_dict(p, with_requester=True) for p in recent_pos_db],
        "pending_approvals":[po_dict(p) for p in pending_db],
    })


# ── PO List ───────────────────────────────────────────────────────────────────

@router.get("/pos", response_class=HTMLResponse)
async def po_list(
    request: Request,
    status: str = "",
    session: AsyncSession = Depends(get_session),
):
    user = await get_user_from_cookie(request, session)
    if not user:
        return to_login()

    q = (
        select(PurchaseOrder)
        .options(
            selectinload(PurchaseOrder.requester),
            selectinload(PurchaseOrder.vendor),
        )
        .order_by(desc(PurchaseOrder.created_at))
        .limit(100)
    )

    if user.role == UserRole.REQUESTER:
        q = q.where(PurchaseOrder.requester_id == user.id)

    if status:
        try:
            q = q.where(PurchaseOrder.status == POStatus(status))
        except ValueError:
            pass

    result = await session.execute(q)
    pos_db = result.scalars().all()

    pos = [{
        "id":            str(p.id),
        "po_number":     p.po_number,
        "status":        p.status.value,
        "priority":      p.priority.value,
        "po_category":   p.po_category,
        "total_amount":  float(p.total_amount),
        "required_by":   p.required_by,
        "created_at":    p.created_at,
        "requester_name":p.requester.full_name if p.requester else "—",
        "requester_id":  str(p.requester_id),
        "vendor_name":   p.vendor.name if p.vendor else "—",
    } for p in pos_db]

    return templates.TemplateResponse("po_list.html", {
        "request":       request,
        "current_user":  user,
        "active_page":   "pos",
        "pending_count": 0,
        "pos":           pos,
        "status_filter": status,
    })


# ── New PO form ───────────────────────────────────────────────────────────────

@router.get("/pos/new", response_class=HTMLResponse)
async def new_po_form(request: Request, session: AsyncSession = Depends(get_session)):
    user = await get_user_from_cookie(request, session)
    if not user:
        return to_login()

    from datetime import date
    vendors     = (await session.execute(select(Vendor).where(Vendor.is_active == True))).scalars().all()
    departments = (await session.execute(select(Department).where(Department.is_active == True))).scalars().all()
    projects    = (await session.execute(select(Project).where(Project.is_active == True))).scalars().all()

    return templates.TemplateResponse("po_form.html", {
        "request":        request,
        "current_user":   user,
        "active_page":    "po_new",
        "pending_count":  0,
        "po":             None,
        "vendors":        vendors,
        "departments":    departments,
        "projects":       projects,
        "today":          date.today().isoformat(),
        "existing_items": None,
    })


# ── PO Detail ─────────────────────────────────────────────────────────────────

@router.get("/pos/{po_id}", response_class=HTMLResponse)
async def po_detail(
    po_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    user = await get_user_from_cookie(request, session)
    if not user:
        return to_login()

    from app.services.po_service import POService
    po = await POService.get_po_detail(session, UUID(po_id))
    if not po:
        raise HTTPException(404, "PO not found")

    return templates.TemplateResponse("po_detail.html", {
        "request":       request,
        "current_user":  user,
        "active_page":   "pos",
        "pending_count": 0,
        "po":            po,
    })
