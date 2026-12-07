import secrets
from datetime import date, datetime, timezone
from typing import List, Optional

from sqlmodel import Field, Relationship, SQLModel


class User(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    email: str = Field(index=True, unique=True)
    password_hash: str
    name: str = ""
    # Secret used in the private calendar-subscription link.
    calendar_token: str = Field(default_factory=lambda: secrets.token_urlsafe(24), index=True)
    reminders_enabled: bool = True
    reminded_through: Optional[date] = None  # last day whose reminders were handled
    digest_enabled: Optional[bool] = None  # monthly action-plan email; None means on
    last_digest_on: Optional[date] = None
    is_demo: Optional[bool] = None  # sample account from "Try the demo", deleted after a day
    # Bumped on logout and password reset, which ends every existing login (sessions are signed cookies).
    session_epoch: Optional[int] = None
    # Subscription (set by Stripe webhooks; see app.billing). None means never subscribed.
    plan_status: Optional[str] = None  # active | cancelling | cancelled | past_due
    plan_interval: Optional[str] = None  # month | year
    stripe_customer_id: Optional[str] = None
    stripe_subscription_id: Optional[str] = None
    subscribed_on: Optional[date] = None
    renews_on: Optional[date] = None
    cooling_off_ends: Optional[date] = None  # end of the current 14-day cooling-off period, if any
    last_payment_intent: Optional[str] = None
    last_payment_pence: Optional[int] = None
    last_payment_on: Optional[date] = None
    last_reminder_on: Optional[date] = None  # last renewal reminder notice sent
    last_seen_on: Optional[date] = None  # last day the landlord used the site (for the owner dashboard)
    trial_ends_on: Optional[date] = None  # free trial (see app.access); set once paid plans are switched on
    trial_notice: Optional[str] = None  # last trial email sent: 3days | ended
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    properties: List["Property"] = Relationship(back_populates="owner")


class Property(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    address: str
    postcode: str
    bedrooms: int = 1
    occupants: int = 1
    rent_amount_gbp: float = 0
    rent_frequency: str = "monthly"  # monthly | weekly | four_weekly
    bills_included: bool = False
    has_gas: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    # Tenancy (all optional: a property without a tenancy start date is treated as not let yet).
    tenancy_start: Optional[date] = None
    deposit_amount_gbp: Optional[float] = None
    deposit_received_on: Optional[date] = None
    deposit_protected_on: Optional[date] = None
    deposit_scheme: Optional[str] = None  # see app.tenancy.DEPOSIT_SCHEMES
    prescribed_info_on: Optional[date] = None
    written_terms_on: Optional[date] = None  # written statement of terms, or the 2026 Information Sheet
    # HMO licence
    hmo_licence_required: Optional[bool] = None
    hmo_licence_number: Optional[str] = None
    hmo_licence_expiry: Optional[date] = None
    # National landlord register ("Register your rental property")
    register_region: Optional[str] = None  # see app.register.REGIONS; None = work it out from the postcode
    registered_on: Optional[date] = None
    registration_number: Optional[str] = None
    # Tenants' email addresses (comma-separated), for sending certificate copies.
    tenant_emails: Optional[str] = None
    # Rent tracking starts from this due date (defaults to the tenancy start).
    rent_tracking_from: Optional[date] = None
    # No longer used (kept so existing data isn't lost).
    uc_arrears_gbp: Optional[float] = None
    arrears_alert_level: Optional[int] = None  # 0 none, 1 a payment behind

    owner: Optional["User"] = Relationship(back_populates="properties")
    certificates: List["Certificate"] = Relationship(back_populates="property")
    right_to_rent: List["RightToRentCheck"] = Relationship(back_populates="property")
    rent_payments: List["RentPayment"] = Relationship()
    repairs: List["RepairRequest"] = Relationship()


class Certificate(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    property_id: int = Field(foreign_key="property.id")
    cert_type: str  # see rules.CertType
    issue_date: Optional[date] = None
    expiry_date: Optional[date] = None
    epc_rating: Optional[str] = None
    outcome: Optional[str] = None  # EICR result: satisfactory | unsatisfactory | remedied
    reference: Optional[str] = None
    file_name: Optional[str] = None
    extracted_by: str = "manual"  # manual | ai | text_rules
    approved: bool = False  # human-approve step before it counts
    given_to_tenants_on: Optional[date] = None  # gas and EICR copies are due within 28 days of the check
    uploaded_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    property: Optional["Property"] = Relationship(back_populates="certificates")


class PasswordResetToken(SQLModel, table=True):
    """Single-use reset link. Only a hash of the token is stored."""

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    token_hash: str = Field(index=True, unique=True)
    expires_at: datetime
    used: bool = False


class EvidenceEntry(SQLModel, table=True):
    """An append-only record for disputes: entries are never edited after saving."""

    id: Optional[int] = Field(default=None, primary_key=True)
    property_id: int = Field(foreign_key="property.id", index=True)
    occurred_on: date
    category: str  # see app.main.EVIDENCE_CATEGORIES
    title: str
    notes: str = ""
    file_name: Optional[str] = None
    original_file_name: Optional[str] = None
    file_sha256: Optional[str] = None  # proves the file hasn't changed since upload
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class LandingVisit(SQLModel, table=True):
    """One row per visitor session that saw the landing page, tagged with its price variant."""

    id: Optional[int] = Field(default=None, primary_key=True)
    variant: str = Field(index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class WaitlistSignup(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    email: str = Field(index=True, unique=True)
    variant: str = Field(index=True)
    price_gbp: int
    properties_count: Optional[int] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class RightToRentCheck(SQLModel, table=True):
    """When a tenant's right to rent was checked. Only what's needed to schedule follow-ups:
    no document details or immigration status beyond whether permission is time-limited."""

    id: Optional[int] = Field(default=None, primary_key=True)
    property_id: int = Field(foreign_key="property.id", index=True)
    tenant_name: str
    checked_on: date
    time_limited: bool = False
    permission_ends: Optional[date] = None
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    property: Optional["Property"] = Relationship(back_populates="right_to_rent")


class AssistantMessage(SQLModel, table=True):
    """The landlord's conversation with the AI assistant (their own questions and its answers)."""

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    role: str  # user | assistant
    content: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)


class SubscriptionEvent(SQLModel, table=True):
    """Durable record of subscription notices and changes (pre-contract info, reminders, cancellations)."""

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    kind: str  # subscribed | reminder | renewed | cancel_requested | cancelled | refunded | payment_failed
    detail: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ProcessedStripeEvent(SQLModel, table=True):
    """Stripe can send the same webhook event more than once; each one is handled only once."""

    id: str = Field(primary_key=True)  # Stripe's event id, evt_...
    kind: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class AdminAccessLog(SQLModel, table=True):
    """Who opened the owner pages and when, so access to account information can be checked later."""

    id: Optional[int] = Field(default=None, primary_key=True)
    admin_email: str
    path: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)


class RentPayment(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    property_id: int = Field(foreign_key="property.id", index=True)
    paid_on: date
    amount_gbp: float
    method: str = "bank_transfer"  # bank_transfer | standing_order | cash | universal_credit | other
    note: str = ""
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class RepairRequest(SQLModel, table=True):
    """A repair the tenant reported, with the dates each step happened."""

    id: Optional[int] = Field(default=None, primary_key=True)
    property_id: int = Field(foreign_key="property.id", index=True)
    reported_on: date
    category: str  # see app.repairs.CATEGORIES
    title: str
    details: str = ""
    investigated_on: Optional[date] = None
    summary_sent_on: Optional[date] = None
    made_safe_on: Optional[date] = None
    completed_on: Optional[date] = None
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class Inventory(SQLModel, table=True):
    """A check-in or check-out inventory. Locked once signed off, so it can't be changed afterwards."""

    id: Optional[int] = Field(default=None, primary_key=True)
    property_id: int = Field(foreign_key="property.id", index=True)
    kind: str  # check_in | check_out
    conducted_on: date
    tenant_names: str = ""
    notes: str = ""
    locked_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    items: List["InventoryItem"] = Relationship()


class InventoryItem(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    inventory_id: int = Field(foreign_key="inventory.id", index=True)
    room: str
    item: str
    condition: str  # see app.inventory.CONDITIONS
    notes: str = ""
    photo_file: Optional[str] = None
    photo_sha256: Optional[str] = None
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class Transaction(SQLModel, table=True):
    """Income or expense records from the retired tax records feature. Kept so existing data isn't lost,
    and still included in the data export and deleted with the account."""

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    property_id: Optional[int] = Field(default=None, foreign_key="property.id", index=True)
    occurred_on: date = Field(index=True)
    kind: str  # income | expense
    category: str
    amount_gbp: float
    description: str = ""
    rent_payment_id: Optional[int] = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
