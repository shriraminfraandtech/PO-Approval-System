"""
Approval Engine — PO State Machine
====================================
Uses the `transitions` library to manage PO lifecycle.
Each method maps directly to a client-approved workflow state
from the Approval Matrix sheet.

State flow:
  draft → submitted → l1_approved → l2_approved → l3_approved → approved
                ↓           ↓             ↓              ↓
             rejected    rejected      rejected        rejected
                ↓
             returned (back to requester for info)
"""
from datetime import datetime
from decimal import Decimal
from typing import Optional
from uuid import UUID

from transitions import Machine

from app.models.models import (
    POStatus, ApprovalAction, AuditAction,
    PurchaseOrder, ApprovalStep, ApprovalChain, AuditLog, User
)


# ── State machine definition ──────────────────────────────────────────────────

STATES = [s.value for s in POStatus]

# Use string values as transition sources/destinations
TRANSITIONS = [
    # Submit for approval
    {"trigger": "submit",     "source": "draft",        "dest": "submitted"},
    {"trigger": "submit",     "source": "returned",     "dest": "submitted"},

    # L1 actions
    {"trigger": "approve_l1", "source": "submitted",    "dest": "l1_approved"},
    {"trigger": "reject",     "source": "submitted",    "dest": "rejected"},
    {"trigger": "return_po",  "source": "submitted",    "dest": "returned"},

    # L2 actions
    {"trigger": "approve_l2", "source": "l1_approved",  "dest": "l2_approved"},
    {"trigger": "reject",     "source": "l1_approved",  "dest": "rejected"},
    {"trigger": "return_po",  "source": "l1_approved",  "dest": "returned"},

    # L3 actions
    {"trigger": "approve_l3", "source": "l2_approved",  "dest": "l3_approved"},
    {"trigger": "reject",     "source": "l2_approved",  "dest": "rejected"},
    {"trigger": "return_po",  "source": "l2_approved",  "dest": "returned"},

    # L4 / final approval
    {"trigger": "approve_l4", "source": "l3_approved",  "dest": "approved"},
    {"trigger": "reject",     "source": "l3_approved",  "dest": "rejected"},

    # Skip levels: if fewer levels needed, go straight to approved
    {"trigger": "approve_final","source": "l1_approved","dest": "approved"},
    {"trigger": "approve_final","source": "l2_approved","dest": "approved"},
    {"trigger": "approve_final","source": "l3_approved","dest": "approved"},
    {"trigger": "approve_final","source": "submitted",  "dest": "approved"},

    # Finance closes
    {"trigger": "close",      "source": "approved",     "dest": "closed"},

    # Requester cancels
    {"trigger": "cancel",     "source": "draft",        "dest": "cancelled"},
    {"trigger": "cancel",     "source": "returned",     "dest": "cancelled"},
]


class POStateMachine:
    """
    Wraps a PurchaseOrder model with state machine transitions.
    Usage:
        sm = POStateMachine(purchase_order)
        sm.submit()          # PO status → SUBMITTED
        sm.approve_l1()      # PO status → L1_APPROVED
    """

    def __init__(self, po):
        self.po = po
        self.machine = Machine(
            model=self,
            states=STATES,
            transitions=TRANSITIONS,
            initial=po.status.value,
            ignore_invalid_triggers=False,
            auto_transitions=False,
        )

    @property
    def current_state(self) -> POStatus:
        return POStatus(self.state)


# ── Approval Engine Service ───────────────────────────────────────────────────

class ApprovalEngine:
    """
    High-level service called by API endpoints.
    Handles routing logic, level resolution, and persistence.
    """

    @staticmethod
    def resolve_required_levels(
        po_category: str,
        total_amount: Decimal,
        chains: list[ApprovalChain],
    ) -> int:
        """
        Given a PO category + amount, find the matching ApprovalChain
        and return the number of approval levels required.
        Defaults to 2 if no chain matches.
        """
        for chain in chains:
            if chain.po_category != po_category:
                continue
            amount_ok = total_amount >= chain.min_amount
            if chain.max_amount is not None:
                amount_ok = amount_ok and total_amount <= chain.max_amount
            if amount_ok and chain.is_active:
                return chain.required_levels
        return 2  # safe default

    @staticmethod
    def get_next_trigger(current_status: POStatus, required_levels: int) -> str:
        """
        Determine which state machine trigger to call for an approval action.
        Automatically uses approve_final when the current level is the last one.
        """
        level_map = {
            POStatus.SUBMITTED:   (1, "approve_l1"),
            POStatus.L1_APPROVED: (2, "approve_l2"),
            POStatus.L2_APPROVED: (3, "approve_l3"),
            POStatus.L3_APPROVED: (4, "approve_l4"),
        }
        if current_status not in level_map:
            raise ValueError(f"Cannot approve from status: {current_status}")

        level, trigger = level_map[current_status]
        # If this is the final required level, use approve_final
        if level >= required_levels:
            return "approve_final"
        return trigger

    @staticmethod
    def can_user_approve(user: User, po: PurchaseOrder) -> tuple[bool, str]:
        """
        Returns (can_approve, reason).
        Checks role vs current PO level.
        """
        from app.models.models import UserRole

        role_level_map = {
            UserRole.L1_APPROVER: [POStatus.SUBMITTED],
            UserRole.L2_APPROVER: [POStatus.L1_APPROVED],
            UserRole.L3_APPROVER: [POStatus.L2_APPROVED],
            UserRole.L4_APPROVER: [POStatus.L3_APPROVED],
            UserRole.ADMIN:       list(POStatus),  # admin can act anywhere
        }

        allowed_statuses = role_level_map.get(user.role, [])
        if not allowed_statuses:
            return False, "Your role does not have approval permissions"

        if po.status not in allowed_statuses:
            return False, (
                f"PO is at status '{po.status.value}' — "
                f"your role approves at a different level"
            )

        if po.requester_id == user.id:
            return False, "You cannot approve your own PO"

        return True, ""

    @staticmethod
    def build_audit_log(
        po: PurchaseOrder,
        actor: User,
        action: AuditAction,
        from_status: POStatus,
        to_status: POStatus,
        comments: Optional[str] = None,
    ) -> AuditLog:
        return AuditLog(
            purchase_order_id=po.id,
            actor_id=actor.id,
            action=action,
            from_status=from_status,
            to_status=to_status,
            comments=comments,
        )

    @staticmethod
    def build_approval_step(
        po: PurchaseOrder,
        approver: User,
        level: int,
        action: ApprovalAction,
        comments: Optional[str] = None,
        delegated_from_id: Optional[UUID] = None,
    ) -> ApprovalStep:
        return ApprovalStep(
            purchase_order_id=po.id,
            approver_id=approver.id,
            level=level,
            action=action,
            comments=comments,
            acted_at=datetime.utcnow(),
            delegated_from_id=delegated_from_id,
        )

    @staticmethod
    def current_approval_level(status: POStatus) -> int:
        """Returns the numeric level the PO is currently waiting at."""
        return {
            POStatus.SUBMITTED:   1,
            POStatus.L1_APPROVED: 2,
            POStatus.L2_APPROVED: 3,
            POStatus.L3_APPROVED: 4,
        }.get(status, 0)
