"""
PO Service — business logic layer between API endpoints and the DB.
All database writes go through here, keeping endpoints thin.
"""
from datetime import datetime
from decimal import Decimal
from typing import Optional
from uuid import UUID, uuid4

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.models import (
    PurchaseOrder, POLineItem, ApprovalStep, AuditLog, ApprovalChain,
    POStatus, ApprovalAction, AuditAction, User, POPriority
)
from app.schemas.po import POCreate, POLineItemCreate, POApproveRequest
from app.services.approval_engine import ApprovalEngine, POStateMachine


class POService:

    # ── PO Number Generation ──────────────────────────────────────────────────

    @staticmethod
    async def generate_po_number(session: AsyncSession) -> str:
        """Generates sequential PO numbers: PO-2026-0001"""
        year = datetime.utcnow().year
        result = await session.execute(
            select(func.count(PurchaseOrder.id)).where(
                func.extract("year", PurchaseOrder.created_at) == year
            )
        )
        count = result.scalar_one() + 1
        return f"PO-{year}-{count:04d}"

    # ── Create PO ─────────────────────────────────────────────────────────────

    @staticmethod
    async def create_po(
        session: AsyncSession,
        data: POCreate,
        requester: User,
        chains: list[ApprovalChain],
    ) -> PurchaseOrder:

        # Calculate totals from line items
        subtotal = Decimal(0)
        gst_total = Decimal(0)
        line_items = []

        for i, item_data in enumerate(data.line_items):
            amount    = item_data.quantity * item_data.unit_rate
            gst_amt   = amount * (item_data.gst_percent / 100)
            total     = amount + gst_amt
            subtotal  += amount
            gst_total += gst_amt

            line_items.append(POLineItem(
                sort_order=i,
                description=item_data.description,
                unit_of_measure=item_data.unit_of_measure,
                quantity=item_data.quantity,
                unit_rate=item_data.unit_rate,
                amount=amount,
                gst_percent=item_data.gst_percent,
                gst_amount=gst_amt,
                total=total,
            ))

        grand_total = subtotal + gst_total

        # Resolve approval chain
        required_levels = ApprovalEngine.resolve_required_levels(
            data.po_category, grand_total, chains
        )

        po_number = await POService.generate_po_number(session)

        po = PurchaseOrder(
            po_number=po_number,
            requester_id=requester.id,
            department_id=data.department_id,
            project_id=data.project_id,
            vendor_id=data.vendor_id,
            po_category=data.po_category,
            description=data.description,
            delivery_address=data.delivery_address,
            required_by=data.required_by,
            payment_terms=data.payment_terms,
            priority=data.priority,
            subtotal=subtotal,
            gst_amount=gst_total,
            total_amount=grand_total,
            required_levels=required_levels,
            status=POStatus.DRAFT,
        )

        session.add(po)
        await session.flush()  # get po.id

        for item in line_items:
            item.purchase_order_id = po.id
            session.add(item)

        # Audit log
        session.add(AuditLog(
            purchase_order_id=po.id,
            actor_id=requester.id,
            action=AuditAction.CREATED,
            from_status=None,
            to_status=POStatus.DRAFT,
        ))

        await session.commit()
        await session.refresh(po)
        return po

    # ── Submit PO ─────────────────────────────────────────────────────────────

    @staticmethod
    async def submit_po(
        session: AsyncSession,
        po: PurchaseOrder,
        requester: User,
    ) -> PurchaseOrder:
        if po.requester_id != requester.id:
            raise PermissionError("Only the requester can submit this PO")
        if po.status not in (POStatus.DRAFT, POStatus.RETURNED):
            raise ValueError(f"Cannot submit PO in status: {po.status}")

        sm = POStateMachine(po)
        prev = po.status
        sm.submit()
        po.status = sm.current_state
        po.submitted_at = datetime.utcnow()
        po.current_level = 1

        session.add(AuditLog(
            purchase_order_id=po.id,
            actor_id=requester.id,
            action=AuditAction.SUBMITTED,
            from_status=prev,
            to_status=po.status,
        ))

        await session.commit()
        await session.refresh(po)
        return po

    # ── Approve / Reject / Return PO ──────────────────────────────────────────

    @staticmethod
    async def process_approval(
        session: AsyncSession,
        po: PurchaseOrder,
        approver: User,
        req: POApproveRequest,
    ) -> PurchaseOrder:

        can, reason = ApprovalEngine.can_user_approve(approver, po)
        if not can:
            raise PermissionError(reason)

        prev_status = po.status
        current_level = ApprovalEngine.current_approval_level(po.status)
        sm = POStateMachine(po)

        if req.action == ApprovalAction.APPROVE:
            trigger = ApprovalEngine.get_next_trigger(po.status, po.required_levels)
            getattr(sm, trigger)()
            po.status = sm.current_state
            po.current_level = current_level
            audit_action = AuditAction.APPROVED

            if po.status == POStatus.APPROVED:
                po.approved_at = datetime.utcnow()

        elif req.action == ApprovalAction.REJECT:
            if not req.comments:
                raise ValueError("Rejection reason (comments) is required")
            sm.reject()
            po.status = sm.current_state
            po.rejection_reason = req.comments
            po.rejected_at = datetime.utcnow()
            audit_action = AuditAction.REJECTED

        elif req.action == ApprovalAction.RETURN:
            if not req.comments:
                raise ValueError("Return reason (comments) is required")
            sm.return_po()
            po.status = sm.current_state
            po.return_reason = req.comments
            po.current_level = 0
            audit_action = AuditAction.RETURNED

        else:
            raise ValueError(f"Unknown action: {req.action}")

        # Record the approval step
        session.add(ApprovalEngine.build_approval_step(
            po, approver, current_level, req.action, req.comments
        ))

        # Audit log
        session.add(ApprovalEngine.build_audit_log(
            po, approver, audit_action, prev_status, po.status, req.comments
        ))

        await session.commit()
        await session.refresh(po)
        return po

    # ── Get PO with relations ─────────────────────────────────────────────────

    @staticmethod
    async def get_po_detail(
        session: AsyncSession,
        po_id: UUID,
    ) -> Optional[PurchaseOrder]:
        result = await session.execute(
            select(PurchaseOrder)
            .where(PurchaseOrder.id == po_id)
            .options(
                selectinload(PurchaseOrder.requester),
                selectinload(PurchaseOrder.vendor),
                selectinload(PurchaseOrder.department),
                selectinload(PurchaseOrder.project),
                selectinload(PurchaseOrder.line_items),
                selectinload(PurchaseOrder.approval_steps).selectinload(ApprovalStep.approver),
                selectinload(PurchaseOrder.audit_logs).selectinload(AuditLog.actor),
                selectinload(PurchaseOrder.attachments),
            )
        )
        return result.scalar_one_or_none()

    # ── List POs ──────────────────────────────────────────────────────────────

    @staticmethod
    async def list_pos(
        session: AsyncSession,
        user: User,
        status: Optional[POStatus] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[PurchaseOrder]:
        from app.models.models import UserRole

        q = select(PurchaseOrder).options(
            selectinload(PurchaseOrder.requester),
            selectinload(PurchaseOrder.vendor),
        ).order_by(PurchaseOrder.created_at.desc()).limit(limit).offset(offset)

        # Requesters see only their own POs
        if user.role == UserRole.REQUESTER:
            q = q.where(PurchaseOrder.requester_id == user.id)

        if status:
            q = q.where(PurchaseOrder.status == status)

        result = await session.execute(q)
        return result.scalars().all()
