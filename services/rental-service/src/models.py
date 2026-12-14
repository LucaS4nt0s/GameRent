from datetime import datetime, timezone
from enum import Enum
from typing import List, Optional
from pydantic import BaseModel, Field, field_validator

import naming
from security_validators import SafeEmail, SafeHttpsImageUrl, SafeStr, SafeText

class RentalStatus(str, Enum):
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"


class PaymentMethod(str, Enum):
    PIX = "PIX"
    CREDIT_CARD = "CREDIT_CARD"
    DEBIT_CARD = "DEBIT_CARD"

class RentalCreateRequest(BaseModel):
    renter_name: SafeStr = Field(..., min_length=1, max_length=100, example="João da Silva")
    renter_email: SafeEmail = Field(..., example="joao.silva@exemplo.com")
    game_id: int = Field(..., gt=0, example=1)
    rental_days: int = Field(..., ge=1, le=30, example=3)
    lamport_clock: Optional[int] = Field(None, ge=0, description="Relógio de Lamport opcional enviado no payload")

class RentalResponse(BaseModel):
    rental_id: str
    urn: str = ""
    game_id: int
    game_urn: str = ""
    game_title: str
    owner_id: str = ""
    owner_name: str = ""
    renter_name: str
    renter_email: str
    rental_days: int
    daily_rate: float
    total_price: float
    status: RentalStatus
    lamport_clock: int = 1
    created_at: str
    returned_at: Optional[str] = None
    cancelled_at: Optional[str] = None
    saga_id: Optional[str] = None
    payment_method: Optional[str] = None
    reviewed: bool = False
    served_by_node: str = ""

    @field_validator("owner_id", "owner_name", mode="before")
    @classmethod
    def _none_str_to_empty(cls, v):
        return "" if v is None else v

    def model_post_init(self, __context) -> None:
        if not self.urn:
            try:
                self.urn = naming.rental_urn(self.rental_id)
            except ValueError:
                # Registro legado com id fora do padrão UUID: não derruba a listagem inteira
                self.urn = ""
        if not self.game_urn:
            self.game_urn = naming.game_urn(self.game_id)
        if not self.served_by_node:
            self.served_by_node = naming.node_urn("rental-service")


class DNSResolutionInfo(BaseModel):
    target_hostname: str
    resolved_ips: List[str]
    status: str
    error_message: Optional[str] = None


class DynamoDBStatusInfo(BaseModel):
    connected: bool
    table_name: str
    mode: str
    endpoint_url: Optional[str] = None


class DiscoveryResponse(BaseModel):
    service: str
    node_urn: str
    instance_id: str
    hostname: str
    local_ip: str
    dns_target: str
    dns_resolution: DNSResolutionInfo
    lamport_clock: int
    dynamodb: DynamoDBStatusInfo
    timestamp: str
    # Esquema formal de nomeação (issue #5)
    region: Optional[str] = None
    local_ips: List[str] = Field(default_factory=list)
    internal_domain: Optional[str] = None
    dns: List[dict] = Field(default_factory=list)
    urn_schema: dict = Field(default_factory=dict)
    # Resiliência S2S (RF-08 / issue #46)
    circuit_breaker: Optional[dict] = None


class CheckoutItemRequest(BaseModel):
    game_id: int = Field(..., gt=0, example=1)
    rental_days: int = Field(..., ge=1, le=30, example=3)


class CheckoutRequest(BaseModel):
    items: List[CheckoutItemRequest] = Field(..., min_length=1, max_length=10)
    payment_method: PaymentMethod = Field(PaymentMethod.PIX)
    idempotency_key: Optional[SafeStr] = Field(None, min_length=1, max_length=128)
    simulate_payment_failure: bool = Field(False)
    renter_name: Optional[SafeStr] = Field(None, min_length=1, max_length=100)
    renter_email: Optional[SafeEmail] = None
    lamport_clock: Optional[int] = Field(None, ge=0)

    @field_validator("items")
    @classmethod
    def _no_duplicate_games(cls, v: List[CheckoutItemRequest]) -> List[CheckoutItemRequest]:
        ids = [item.game_id for item in v]
        if len(ids) != len(set(ids)):
            raise ValueError("O carrinho não pode conter game_id duplicado.")
        return v


class SagaStep(BaseModel):
    step: int
    game_id: Optional[int] = None
    rental_id: Optional[str] = None
    action: str
    status: str
    detail: Optional[str] = None
    lamport_clock: int
    timestamp: str


class SagaResponse(BaseModel):
    saga_id: str
    status: str
    renter_email: str
    renter_name: str
    payment_method: str
    idempotency_key: Optional[str] = None
    total_price: float = 0.0
    rental_ids: List[str] = Field(default_factory=list)
    rentals: List[RentalResponse] = Field(default_factory=list)
    failed_game_id: Optional[int] = None
    failure_status: Optional[int] = None
    failure_detail: Optional[str] = None
    steps: List[SagaStep] = Field(default_factory=list)
    lamport_clock: int = 1
    created_at: str
    completed_at: Optional[str] = None
    idempotent_replay: bool = False
    served_by_node: str = ""

    def model_post_init(self, __context) -> None:
        if not self.served_by_node:
            self.served_by_node = naming.node_urn("rental-service")


class ReviewCreateRequest(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    comment: Optional[SafeText] = Field(None, max_length=500)


class ReviewResponse(BaseModel):
    review_id: str
    game_id: int
    rental_id: str
    reviewer_name: str
    rating: int
    comment: Optional[str] = None
    created_at: str


class CartGameSnapshot(BaseModel):
    id: int = Field(..., gt=0)
    title: Optional[SafeStr] = Field(default=None, max_length=200)
    category: Optional[SafeStr] = Field(default=None, max_length=80)
    price_per_day: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    owner_id: Optional[SafeStr] = Field(default=None, max_length=128)
    owner_name: Optional[SafeStr] = Field(default=None, max_length=120)
    image_url: Optional[SafeHttpsImageUrl] = None
    status: Optional[SafeStr] = Field(default=None, max_length=40)
    distance_km: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    city: Optional[SafeStr] = Field(default=None, max_length=100)
    uf: Optional[SafeStr] = Field(default=None, max_length=10)


class CartItemPayload(BaseModel):
    game: CartGameSnapshot
    days: int = Field(..., ge=1, le=30)


class CartUpdateRequest(BaseModel):
    items: List[CartItemPayload] = Field(default_factory=list, max_length=10)

    @field_validator("items")
    @classmethod
    def _no_duplicate_games(cls, v: List[CartItemPayload]) -> List[CartItemPayload]:
        ids = [str(item.game.id) for item in v]
        if len(ids) != len(set(ids)):
            raise ValueError("O carrinho não pode conter game_id duplicado.")
        return v


class CartResponse(BaseModel):
    user_id: str
    items: List[CartItemPayload] = Field(default_factory=list)
    updated_at: Optional[str] = None


