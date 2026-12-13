from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, List, Literal, Optional
from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator

import naming
from geo_utils import VALID_UFS, nearest_ibge_city
from security_validators import SafeEmail, SafeHttpsImageUrl, SafeStr, SafeText, validate_safe_str

ConsistencyMode = Literal["strong", "eventual"]


def _validate_uf(value: str) -> str:
    cleaned = validate_safe_str(value, allow_multiline=False).strip().upper()
    if cleaned not in VALID_UFS:
        raise ValueError("UF inválida: informe uma sigla brasileira de 2 letras.")
    return cleaned


SafeUF = Annotated[str, AfterValidator(_validate_uf)]


class GameStatus(str, Enum):
    AVAILABLE = "AVAILABLE"
    RENTED = "RENTED"
    MAINTENANCE = "MAINTENANCE"


class GameCreateRequest(BaseModel):
    title: SafeStr = Field(..., min_length=1, max_length=120)
    description: SafeText = Field(..., min_length=1, max_length=1000)
    category: SafeStr = Field(..., min_length=1, max_length=50)
    price_per_day: float = Field(..., gt=0, le=5000)
    owner_id: SafeStr = Field(..., min_length=1, max_length=128)
    owner_name: SafeStr = Field(..., min_length=1, max_length=100)
    latitude: float = Field(..., ge=-90.0, le=90.0)
    longitude: float = Field(..., ge=-180.0, le=180.0)
    city: Optional[SafeStr] = Field(None, min_length=1, max_length=100, description="Município onde o jogo se encontra")
    uf: Optional[SafeUF] = Field(None, description="Sigla da UF (2 letras)")
    max_radius_km: float = Field(15.0, gt=0, le=200.0, description="Raio máximo de atendimento do locador em km")
    image_url: Optional[SafeHttpsImageUrl] = Field(
        None,
        description="Link público HTTPS da foto da caixa do jogo (opcional)",
    )


class GameUpdateRequest(BaseModel):
    title: Optional[SafeStr] = Field(None, min_length=1, max_length=120)
    description: Optional[SafeText] = Field(None, min_length=1, max_length=1000)
    category: Optional[SafeStr] = Field(None, min_length=1, max_length=50)
    price_per_day: Optional[float] = Field(None, gt=0, le=5000)
    latitude: Optional[float] = Field(None, ge=-90.0, le=90.0)
    longitude: Optional[float] = Field(None, ge=-180.0, le=180.0)
    city: Optional[SafeStr] = Field(None, min_length=1, max_length=100, description="Município onde o jogo se encontra")
    uf: Optional[SafeUF] = Field(None, description="Sigla da UF (2 letras)")
    max_radius_km: Optional[float] = Field(None, gt=0, le=200.0, description="Raio máximo de atendimento do locador em km")
    image_url: Optional[SafeHttpsImageUrl] = Field(
        None,
        description="Link público HTTPS da foto da caixa do jogo (opcional; null remove a imagem)",
    )
    version: Optional[int] = Field(None, ge=1, description="Versão esperada para controle otimista")

    @model_validator(mode="after")
    def _validate_partial_update(self):
        fields = self.model_fields_set - {"version"}
        if not fields:
            raise ValueError("Informe ao menos um campo para atualizar.")
        for required_field in ("title", "description", "category", "price_per_day", "latitude", "longitude", "max_radius_km"):
            if required_field in fields and getattr(self, required_field) is None:
                raise ValueError(f"O campo '{required_field}' não pode ser nulo.")
        if ("latitude" in fields) != ("longitude" in fields):
            raise ValueError("Informe latitude e longitude juntas.")
        return self


class GameReserveRequest(BaseModel):
    rental_id: SafeStr = Field(..., min_length=1, max_length=128, description="UUID da locação gerado pelo rental-service")
    renter_name: SafeStr = Field(..., min_length=1, max_length=100, description="Nome do locatário")
    renter_email: Optional[SafeEmail] = Field(None, description="E-mail do locatário (opcional)")
    renter_id: Optional[SafeStr] = Field(None, min_length=1, max_length=128, description="Sub do locatário autenticado para bloqueio de auto-aluguel")
    lamport_clock: Optional[int] = Field(None, ge=0, description="Relógio de Lamport opcional enviado no payload")


class GameReleaseRequest(BaseModel):
    rental_id: Optional[SafeStr] = Field(None, min_length=1, max_length=128, description="UUID da locação que está sendo encerrada (opcional)")
    force: bool = Field(False, description="Liberação administrativa forçada ignorando validação de rental_id")
    lamport_clock: Optional[int] = Field(None, ge=0, description="Relógio de Lamport opcional enviado no payload")


class _GameBase(BaseModel):
    id: int
    urn: str = ""
    title: str
    description: str
    category: str
    price_per_day: float
    status: GameStatus = GameStatus.AVAILABLE
    owner_id: str
    owner_urn: str = ""
    owner_name: str
    version: int = 1
    lamport_clock: int = 1
    current_rental_id: Optional[str] = None
    current_renter_name: Optional[str] = None
    city: str = ""
    uf: str = ""
    max_radius_km: float = 15.0
    image_url: Optional[str] = None
    average_rating: Optional[float] = None
    reviews_count: int = 0
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @field_validator("reviews_count", mode="before")
    @classmethod
    def _none_reviews_count_to_zero(cls, v):
        return 0 if v is None else int(v)

    @field_validator("city", "uf", mode="before")
    @classmethod
    def _none_str_to_empty(cls, v):
        return "" if v is None else v

    @field_validator("max_radius_km", mode="before")
    @classmethod
    def _none_radius_to_default(cls, v):
        return 15.0 if v is None else v

    def model_post_init(self, __context) -> None:
        if not self.urn:
            self.urn = naming.game_urn(self.id)
        if not self.owner_urn:
            self.owner_urn = naming.owner_urn(self.owner_id)


class GamePublicResponse(_GameBase):
    consistency_mode: ConsistencyMode = "strong"
    db_read_latency_ms: float = 0.0
    served_by_node: str = ""


class Game(_GameBase):
    latitude: float
    longitude: float

    def model_post_init(self, __context) -> None:
        super().model_post_init(__context)
        if not self.city or not self.uf:
            nearest = nearest_ibge_city(self.latitude, self.longitude)
            if not self.city:
                self.city = nearest["name"]
            if not self.uf:
                self.uf = nearest["uf"]


class GameNearbyResponse(GamePublicResponse):
    distance_km: float


class CityLocationResponse(BaseModel):
    ibge: int
    name: str
    uf: str
    lat: float
    lon: float


class CepLocationResponse(BaseModel):
    cep: str
    city: str
    uf: str
    neighborhood: Optional[str] = None
    street: Optional[str] = None
    ibge: Optional[int] = None
    lat: float
    lon: float
    provider: str


class StatusUpdatePayload(BaseModel):
    status: GameStatus


class ReviewCreateInternalRequest(BaseModel):
    rental_id: SafeStr = Field(..., min_length=1, max_length=128)
    reviewer_name: SafeStr = Field(..., min_length=1, max_length=100)
    rating: int = Field(..., ge=1, le=5)
    comment: Optional[SafeText] = Field(None, max_length=500)
    lamport_clock: Optional[int] = Field(None, ge=0)


class ReviewPublicResponse(BaseModel):
    review_id: str
    game_id: int
    rental_id: str
    reviewer_name: str
    rating: int
    comment: Optional[str] = None
    created_at: str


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
