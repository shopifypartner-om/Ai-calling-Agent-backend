# models.py - Pydantic request/data models shared across the app.
from typing import List, Optional, Dict
from pydantic import BaseModel


class ProductDetail(BaseModel):
    product_name: str
    product_id:   Optional[str]   = None
    price:        Optional[float] = None
    description:  Optional[str]   = None
    category:     Optional[str]   = None
    quantity:     Optional[int]   = None


class CustomerCallJob(BaseModel):
    name:            str
    phone:           str
    tag:             str = "abandoned_cart"   # abandoned_cart | reorder | win_back | custom
    product_details: List[ProductDetail] = []
    extra_context:   Optional[str] = None
    custom_prompt:   Optional[str] = None     # used when tag == "custom"
    job_id:          Optional[str] = None     # set server-side, do not send in request
    abandoned_id:    Optional[int] = None     # links to Postgres abandoned_customers.caller_id
    store_id:        Optional[str] = None     # DB-free bind/dial calls: store ref
    caller_id:       Optional[str] = None     # DB-free bind/dial calls: caller ref (results key)
    store_name:      Optional[str] = None     # spoken brand name in the greeting
    cart_id:         Optional[int] = None     # cart id sent to the update-cart API


class TriggerCallsRequest(BaseModel):
    customers: List[CustomerCallJob]


class KnowledgeItem(BaseModel):
    doc_id:   str
    content:  str
    metadata: Optional[Dict] = None


class ManualAbandonedCustomer(BaseModel):
    first_name:    str = "Test"
    last_name:     str = "Customer"
    phone:         str                       # any format — will be normalized
    product_title: str = "Vitamin D3"
    price:         Optional[float] = 299.0
    quantity:      int = 1
    store_id:      Optional[str] = None      # associate this row with a store (optional)


class ManualOrderConfirm(BaseModel):
    feed_id:          Optional[int] = None
    delivery_address: str
    payment_mode:     Optional[str] = None
    address_changed:  bool = False


class CallBindData(BaseModel):
    """Call data the other party binds via the bind API (their DB is the source)."""
    store_id:      str
    caller_id:     str
    phone:         str                        # any format — normalized to E.164
    cart_id:       Optional[int]   = None     # cart id for the update-cart API (defaults to caller_id)
    store_name:    Optional[str]   = None     # spoken in the greeting; falls back to Wellness Forever
    first_name:    Optional[str]   = ""
    last_name:     Optional[str]   = ""
    email:         Optional[str]   = None
    product_title: Optional[str]   = "your order"
    total_price:   Optional[float] = None
    currency:      Optional[str]   = "INR"
    quantity:      Optional[int]   = 1
