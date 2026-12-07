"""Validadores de segurança compartilhados entre catalog-service e rental-service (RF-07).

Este arquivo é idêntico nos dois serviços; mantenha ambos em sincronia.
Usa apenas stdlib + Pydantic para rejeitar XSS, SQLi, NoSQL/DynamoDB Injection,
caracteres de controle e SSRF com HTTP 422 antes de atingir a camada de negócio/banco.
"""

import ipaddress
import re
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import AfterValidator

_CONTROL_CHARS_INLINE = re.compile(r"[\x00-\x1f\x7f]")
_CONTROL_CHARS_MULTILINE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_XSS_PATTERNS = (
    re.compile(r"<\s*/?\s*[a-zA-Z!][^>]*>", re.IGNORECASE),
    re.compile(r"<\s*script\b", re.IGNORECASE),
    re.compile(r"\b(?:javascript|vbscript)\s*:", re.IGNORECASE),
    re.compile(r"\bdata\s*:\s*text/html", re.IGNORECASE),
    re.compile(r"\bon[a-z]{2,20}\s*=", re.IGNORECASE),
)

_SQLI_COMMON_PATTERNS = (
    re.compile(r"\bunion\s+(?:all\s+)?select\b", re.IGNORECASE),
    re.compile(r"'\s*(?:or|and)\s*['\"\w]+\s*=\s*['\"\w]+", re.IGNORECASE),
    re.compile(r"\b(?:or|and)\s+1\s*=\s*1\b", re.IGNORECASE),
)

_SQLI_INLINE_PATTERNS = _SQLI_COMMON_PATTERNS + (
    re.compile(r";\s*(?:drop|delete|insert|update|alter|create|truncate|exec|execute)\b", re.IGNORECASE),
    re.compile(r"--|/\*.*\*/", re.DOTALL),
)

# Em texto livre (descrição de anúncio), '--', '/* */' e '; palavra solta' ocorrem em prosa
# legítima; bloqueia apenas instruções SQL reais multi-token.
_SQLI_TEXT_PATTERNS = _SQLI_COMMON_PATTERNS + (
    re.compile(
        r";\s*(?:(?:drop|alter|create|truncate)\s+(?:table|database|schema|index|view)"
        r"|delete\s+from|insert\s+into|update\s+\w+\s+set|exec(?:ute)?\s+\w+)\b",
        re.IGNORECASE,
    ),
)

_NOSQLI_PATTERNS = (
    re.compile(r"(?<!\w)\$(?:ne|gt|gte|lt|lte|where|regex|in|nin|or|and|not|nor|exists|elemMatch|expr)\b", re.IGNORECASE),
    re.compile(r"\{[^}]*\$[a-zA-Z]+"),
    re.compile(r"\battribute_(?:not_)?exists\s*\(", re.IGNORECASE),
)

_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")

_BLOCKED_HOSTS = {"localhost", "metadata.google.internal", "instance-data"}
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".nip.io", ".sslip.io", ".xip.io")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def validate_safe_str(value: str, *, allow_multiline: bool = False) -> str:
    """Rejeita caracteres de controle, XSS, SQL Injection e NoSQL/DynamoDB Injection."""
    ctrl_re = _CONTROL_CHARS_MULTILINE if allow_multiline else _CONTROL_CHARS_INLINE
    if ctrl_re.search(value):
        raise ValueError("Entrada contém caracteres de controle inválidos.")
    for pattern in _XSS_PATTERNS:
        if pattern.search(value):
            raise ValueError("Entrada rejeitada por conter marcação HTML ou script potencialmente inseguro.")
    sqli_patterns = _SQLI_TEXT_PATTERNS if allow_multiline else _SQLI_INLINE_PATTERNS
    for pattern in sqli_patterns:
        if pattern.search(value):
            raise ValueError("Entrada rejeitada por conter padrão suspeito de injeção SQL.")
    for pattern in _NOSQLI_PATTERNS:
        if pattern.search(value):
            raise ValueError("Entrada rejeitada por conter operador suspeito de injeção NoSQL.")
    return value


def validate_safe_email(value: str) -> str:
    """Valida formato estrito de e-mail (<= 254 chars) após checagem anti-injeção."""
    cleaned = value.strip()
    if len(cleaned) < 3 or len(cleaned) > 254:
        raise ValueError("E-mail deve ter entre 3 e 254 caracteres.")
    validate_safe_str(cleaned, allow_multiline=False)
    if not _EMAIL_RE.match(cleaned):
        raise ValueError("Formato de e-mail inválido.")
    return cleaned


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        if _is_forbidden_ip(ip.ipv4_mapped):
            return True
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    return isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET


def validate_safe_image_url(value: str) -> str:
    """Valida URL HTTPS pública de imagem com proteção sintática anti-SSRF via stdlib."""
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 1000:
        raise ValueError("URL da imagem deve ter entre 1 e 1000 caracteres.")
    if _CONTROL_CHARS_INLINE.search(cleaned) or any(ch in cleaned for ch in (" ", "<", ">", "'", '"')):
        raise ValueError("URL da imagem contém caracteres inválidos.")
    if re.search(r"\b(?:javascript|vbscript)\s*:", cleaned, re.IGNORECASE):
        raise ValueError("URL da imagem contém esquema inseguro.")

    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("A URL da imagem deve usar o protocolo https://.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Credenciais embutidas na URL não são permitidas.")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("URL da imagem deve informar um host válido.")
    if host in _BLOCKED_HOSTS or any(host.endswith(suffix) for suffix in _BLOCKED_SUFFIXES):
        raise ValueError("Host interno ou reservado não permitido na URL da imagem.")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Nenhum TLD público é numérico: rejeita formas IPv4 curtas/octais/hex (ex.: 127.1, 0177.0.0.1)
        if "." not in host or host.startswith("0x") or host.rsplit(".", 1)[-1].isdigit():
            raise ValueError("Host inválido ou não público na URL da imagem.")
    else:
        if _is_forbidden_ip(ip):
            raise ValueError("Endereço IP privado, loopback ou de metadados não é permitido.")

    return cleaned


SafeStr = Annotated[str, AfterValidator(lambda v: validate_safe_str(v, allow_multiline=False))]
SafeText = Annotated[str, AfterValidator(lambda v: validate_safe_str(v, allow_multiline=True))]
SafeEmail = Annotated[str, AfterValidator(validate_safe_email)]
SafeHttpsImageUrl = Annotated[str, AfterValidator(validate_safe_image_url)]
