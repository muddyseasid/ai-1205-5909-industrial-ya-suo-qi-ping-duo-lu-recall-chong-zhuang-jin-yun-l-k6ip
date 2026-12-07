"""M8: multi-cylinder procurement order complete-set reservation receipts.

Public entry points::

    from gas_cylinder_recall.order_reservation import (
        OrderReservationService,
        PurchaseOrderRequest,
        ReservationReceipt,
        SourcingPolicy,
        order_from_dict,
    )
"""

from gas_cylinder_recall.order_reservation.contracts import (
    MODE_CROSS_DEPOT,
    MODE_HOME_MULTI_LOT,
    MODE_HOME_SINGLE_LOT,
    MODE_WAIT_SAME_LOT,
    POLICY_BALANCED,
    POLICY_EARLIEST_DELIVERY,
    POLICY_HOME_ONLY,
    POLICY_MIN_PURGE_COST,
    OrderLineRequest,
    OrderValidationError,
    PurchaseOrderRequest,
    ReplenishmentOffer,
    ReservationItemReceipt,
    ReservationReceipt,
    SourcingPolicy,
    SubstitutionConsent,
    STATUS_AWAIT_WAIT,
    STATUS_INCOMPLETE,
    STATUS_RACE_LOST,
    STATUS_RESERVED_COMPLETE,
)
from gas_cylinder_recall.order_reservation.service import (
    OrderReservationService,
    order_from_dict,
)

__all__ = [
    "OrderReservationService",
    "order_from_dict",
    "PurchaseOrderRequest",
    "OrderLineRequest",
    "ReplenishmentOffer",
    "SubstitutionConsent",
    "ReservationReceipt",
    "ReservationItemReceipt",
    "SourcingPolicy",
    "OrderValidationError",
    "STATUS_RESERVED_COMPLETE",
    "STATUS_AWAIT_WAIT",
    "STATUS_INCOMPLETE",
    "STATUS_RACE_LOST",
    "MODE_HOME_SINGLE_LOT",
    "MODE_HOME_MULTI_LOT",
    "MODE_CROSS_DEPOT",
    "MODE_WAIT_SAME_LOT",
    "POLICY_BALANCED",
    "POLICY_EARLIEST_DELIVERY",
    "POLICY_MIN_PURGE_COST",
    "POLICY_HOME_ONLY",
]
