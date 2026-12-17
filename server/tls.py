"""TLS context helpers and self-signed certificate generator."""
from __future__ import annotations

import datetime
import ipaddress
import ssl
from pathlib import Path
from typing import Optional, Sequence, Tuple, Union

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def create_server_ssl_context(certfile: str, keyfile: str) -> ssl.SSLContext:
    """Create a TLS 1.2+ server SSLContext from PEM cert and key files."""
    if not certfile or not str(certfile).strip():
        raise ValueError("certfile must be a non-empty path")
    if not keyfile or not str(keyfile).strip():
        raise ValueError("keyfile must be a non-empty path")

    cert_p = Path(certfile)
    key_p = Path(keyfile)
    if not cert_p.is_file():
        raise FileNotFoundError(f"TLS certificate file not found: {cert_p}")
    if not key_p.is_file():
        raise FileNotFoundError(f"TLS private key file not found: {key_p}")

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert_p), keyfile=str(key_p))
    return ctx


def create_client_ssl_context(
    cafile: Optional[str] = None,
    insecure: bool = False,
) -> ssl.SSLContext:
    """Create a TLS 1.2+ client SSLContext (verified by default, or unverified if insecure=True)."""
    if insecure:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    ctx = ssl.create_default_context(cafile=str(cafile) if cafile else None)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def generate_self_signed_cert(
    cert_path: Union[str, Path],
    key_path: Union[str, Path],
    common_name: str = "localhost",
    san_dns: Sequence[str] = ("localhost",),
    san_ips: Sequence[str] = ("127.0.0.1",),
) -> Tuple[Path, Path]:
    """Generate a 365-day self-signed PEM certificate + RSA private key with SANs."""
    cert_p = Path(cert_path)
    key_p = Path(key_path)
    cert_p.parent.mkdir(parents=True, exist_ok=True)
    key_p.parent.mkdir(parents=True, exist_ok=True)

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.timezone.utc)

    san_entries = [x509.DNSName(d) for d in san_dns] + [
        x509.IPAddress(ipaddress.ip_address(ip)) for ip in san_ips
    ]

    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(ski, critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski),
            critical=False,
        )
    )
    if san_entries:
        builder = builder.add_extension(
            x509.SubjectAlternativeName(san_entries), critical=False
        )

    cert = builder.sign(private_key=key, algorithm=hashes.SHA256())

    cert_p.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_p.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return cert_p, key_p
