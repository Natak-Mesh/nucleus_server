#!/usr/bin/env python3
"""
TAK client data-package builder.

Produces an ATAK/WinTAK "import" data package (.zip) that pre-configures a
connection to *this* TAK server and bundles the public intermediate CA
truststore so the client can auto-enroll.

The package contains ONLY the public CA truststore (caCert.p12) — never a
private key or the server's signing keystore. After import, the user supplies
their own username/password and ATAK/WinTAK mints its own client certificate
via certificate auto-enrollment.

Layout produced (relative to the zip root):

    MANIFEST/manifest.xml      - declares the package + its contents
    certs/caCert.p12           - public intermediate CA truststore
    <hostname>.pref            - connection preferences (host, 8089/ssl, enroll)

iTAK is intentionally NOT supported (it cannot auto-enroll this way).
"""

import io
import os
import uuid
import zipfile

# Default location the setup scripts stage the public truststore to.
DEFAULT_CA_PATH = os.path.expanduser("~/certs/caCert.p12")

# Standard TAK truststore password (confirmed for these units).
CA_PASSWORD = "atakatak"

# TAK certificate-enrollment / TLS streaming port.
ENROLL_PORT = 8089


def _manifest_xml(package_uid, package_name):
    """Render MANIFEST/manifest.xml for an onReceiveImport package."""
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<MissionPackageManifest version="2">\n'
        "  <Configuration>\n"
        f'    <Parameter name="uid" value="{package_uid}"/>\n'
        f'    <Parameter name="name" value="{package_name}"/>\n'
        '    <Parameter name="onReceiveImport" value="true"/>\n'
        '    <Parameter name="onReceiveDelete" value="false"/>\n'
        "  </Configuration>\n"
        "  <Contents>\n"
        '    <Content ignore="false" zipEntry="certs/caCert.p12"/>\n'
        f'    <Content ignore="false" zipEntry="{package_name}.pref"/>\n'
        "  </Contents>\n"
        "</MissionPackageManifest>\n"
    )


def _preference_pref(hostname, mdns_host):
    """
    Render the <hostname>.pref connection preferences.

    Uses the mDNS .local name for the connect string so it resolves regardless
    of the unit's current IP. Enables certificate auto-enrollment + user auth.
    """
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        "<preferences>\n"
        '  <preference version="1" name="cot_streams">\n'
        '    <entry key="count" class="class java.lang.Integer">1</entry>\n'
        f'    <entry key="description0" class="class java.lang.String">{hostname}</entry>\n'
        '    <entry key="enabled0" class="class java.lang.Boolean">true</entry>\n'
        f'    <entry key="connectString0" class="class java.lang.String">{mdns_host}:{ENROLL_PORT}:ssl</entry>\n'
        # Per-stream enrollment/auth keys (suffix 0). These MUST live inside
        # cot_streams and be bound to connectString0 — placing them globally in
        # app_preferences leaves them unbound and enrollment fails right after
        # the user enters credentials.
        '    <entry key="caLocation0" class="class java.lang.String">certs/caCert.p12</entry>\n'

        f'    <entry key="caPassword0" class="class java.lang.String">{CA_PASSWORD}</entry>\n'
        '    <entry key="enrollForCertificateWithTrust0" class="class java.lang.Boolean">true</entry>\n'
        '    <entry key="useAuth0" class="class java.lang.Boolean">true</entry>\n'
        '    <entry key="cacheCreds0" class="class java.lang.String">Cache credentials</entry>\n'
        "  </preference>\n"
        '  <preference version="1" name="com.atakmap.app_preferences">\n'
        '    <entry key="displayServerConnectionWidget" class="class java.lang.Boolean">true</entry>\n'
        "  </preference>\n"
        "</preferences>\n"
    )



def ca_available(ca_path=DEFAULT_CA_PATH):
    """True if the staged CA truststore exists and is readable."""
    return os.path.isfile(ca_path) and os.access(ca_path, os.R_OK)


def build_package(hostname, mdns_host, ca_path=DEFAULT_CA_PATH):
    """
    Build the data package in memory and return (filename, bytes).

    Raises FileNotFoundError if the staged CA truststore is missing.
    """
    if not ca_available(ca_path):
        raise FileNotFoundError(
            f"CA truststore not staged at {ca_path}. "
            "Run scripts/refresh_tak_cert.sh as root."
        )

    package_name = hostname  # e.g. "nucleus-server"
    package_uid = str(uuid.uuid4())

    with open(ca_path, "rb") as fh:
        ca_bytes = fh.read()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("MANIFEST/manifest.xml", _manifest_xml(package_uid, package_name))
        zf.writestr("certs/caCert.p12", ca_bytes)
        zf.writestr(f"{package_name}.pref", _preference_pref(hostname, mdns_host))

    buf.seek(0)
    return (f"{package_name}_enrollment.zip", buf.read())


# ==========================================================================
# Configurable, build-on-demand packages (additive; the functions above are
# left untouched and still back the existing one-tap download).
#
# Two kinds are produced here:
#   * Standard (ATAK/WinTAK auto-enrollment) - public CA truststore only; the
#     user logs in with their own TAK account on first connect and ATAK mints
#     its own client cert. A TAK user account must already exist server-side.
#   * iTAK (soft-cert) - bundles a per-user client identity minted on demand
#     via makeCert.sh. No separate login; the identity is baked in.
# ==========================================================================

import re
import subprocess
from xml.sax.saxutils import escape

# TAK install paths used for minting iTAK client certs.
TAK_HOME = "/opt/tak"
TAK_CERT_DIR = os.path.join(TAK_HOME, "certs")
MAKECERT = os.path.join(TAK_CERT_DIR, "makeCert.sh")
TAK_CERT_FILES = os.path.join(TAK_CERT_DIR, "files")

# Usernames become a cert name and a filename, so keep them strict.
USERNAME_RE = re.compile(r"[A-Za-z0-9_.@-]+")

# The `tak` system user owns makeCert.sh and the minted .p12 files.
TAK_USER = "tak"


def _safe_name(name, fallback="package"):
    """Sanitize a user-supplied name into something filesystem/zip safe."""
    cleaned = re.sub(r"[^A-Za-z0-9_.@-]+", "_", (name or "").strip()).strip("_")
    return cleaned or fallback


def _entry(key, cls, value):
    return (
        f'    <entry key="{key}" class="class java.lang.{cls}">'
        f"{escape(str(value))}</entry>"
    )


def _standard_pref(name, host, port, ca_password):
    """Auto-enrollment config.pref (ATAK/WinTAK). Cert paths use cert/ not certs/."""
    return "\n".join(
        [
            "<?xml version='1.0' standalone='yes'?>",
            "<preferences>",
            '  <preference version="1" name="cot_streams">',
            _entry("count", "Integer", 1),
            _entry("description0", "String", name),
            _entry("enabled0", "Boolean", "true"),
            _entry("connectString0", "String", f"{host}:{port}:ssl"),
            _entry("caLocation0", "String", "cert/caCert.p12"),
            _entry("caPassword0", "String", ca_password),
            _entry("enrollForCertificateWithTrust0", "Boolean", "true"),
            _entry("useAuth0", "Boolean", "true"),
            _entry("cacheCreds0", "String", "Cache credentials"),
            "  </preference>",
            '  <preference version="1" name="com.atakmap.app_preferences">',
            _entry("displayServerConnectionWidget", "Boolean", "true"),
            "  </preference>",
            "</preferences>",
            "",
        ]
    )


def _standard_manifest(package_name):
    return (
        '<MissionPackageManifest version="2">\n'
        "  <Configuration>\n"
        f'    <Parameter name="uid" value="{uuid.uuid4()}"/>\n'
        f'    <Parameter name="name" value="{escape(package_name)}"/>\n'
        '    <Parameter name="onReceiveDelete" value="true"/>\n'
        "  </Configuration>\n"
        "  <Contents>\n"
        '    <Content ignore="false" zipEntry="certs/config.pref"/>\n'
        '    <Content ignore="false" zipEntry="certs/caCert.p12"/>\n'
        "  </Contents>\n"
        "</MissionPackageManifest>\n"
    )


def _itak_pref(name, host, port, ca_password, client_password):
    """Soft-cert config.pref in the flat layout iTAK requires."""
    return "\n".join(
        [
            "<?xml version='1.0' standalone='yes'?>",
            "<preferences>",
            '  <preference version="1" name="cot_streams">',
            _entry("count", "Integer", 1),
            _entry("description0", "String", name),
            _entry("enabled0", "Boolean", "true"),
            _entry("connectString0", "String", f"{host}:{port}:ssl"),
            "  </preference>",
            '  <preference version="1" name="com.atakmap.app_preferences">',
            _entry("displayServerConnectionWidget", "Boolean", "true"),
            _entry("caLocation", "String", "cert/caCert.p12"),
            _entry("caPassword", "String", ca_password),
            _entry("clientPassword", "String", client_password),
            _entry("certificateLocation", "String", "cert/clientCert.p12"),
            "  </preference>",
            "</preferences>",
            "",
        ]
    )


def build_standard_package(name, host, port=ENROLL_PORT, ca_path=DEFAULT_CA_PATH):
    """
    Build an ATAK/WinTAK auto-enrollment package in memory -> (filename, bytes).

    Contains only the public CA truststore; the user logs in with their own TAK
    account on first connect. Raises FileNotFoundError if the CA is not staged.
    """
    if not ca_available(ca_path):
        raise FileNotFoundError(
            f"CA truststore not staged at {ca_path}. "
            "Run scripts/refresh_tak_cert.sh as root."
        )

    package_name = _safe_name(name, "TAK_Server")
    with open(ca_path, "rb") as fh:
        ca_bytes = fh.read()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("certs/config.pref", _standard_pref(name, host, port, CA_PASSWORD))
        zf.writestr("certs/caCert.p12", ca_bytes)
        zf.writestr("MANIFEST/manifest.xml", _standard_manifest(package_name))

    buf.seek(0)
    return (f"{package_name}.zip", buf.read())


def makecert_available():
    """True if this unit can mint iTAK client certs (TAK + makeCert.sh present)."""
    return os.path.isfile(MAKECERT)


def _mint_client_cert(username):
    """
    Return the minted client cert bytes for `username`.

    Runs makeCert.sh as the `tak` user to create files/<username>.p12 if it does
    not already exist (silent reuse otherwise), then reads it back as `tak` (the
    file is mode 0600, owned by tak, so the web app cannot read it directly).
    Raises ValueError / RuntimeError on failure.
    """
    if not USERNAME_RE.fullmatch(username or ""):
        raise ValueError("Username may contain only letters, numbers, . _ - @")
    if not makecert_available():
        raise RuntimeError("makeCert.sh not found - TAK server not configured.")

    p12_path = os.path.join(TAK_CERT_FILES, f"{username}.p12")

    # Mint only if it does not already exist (silent reuse).
    exists = (
        subprocess.run(["sudo", "-n", "-u", TAK_USER, "test", "-f", p12_path]).returncode
        == 0
    )
    if not exists:
        result = subprocess.run(
            ["sudo", "-n", "-u", TAK_USER, MAKECERT, "client", username],
            cwd=TAK_CERT_DIR,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"makeCert.sh failed (exit {result.returncode}): "
                f"{(result.stderr or result.stdout or '').strip()}"
            )

    # Read the (tak-only) cert back through sudo.
    read = subprocess.run(
        ["sudo", "-n", "-u", TAK_USER, "cat", p12_path],
        capture_output=True,
        timeout=30,
    )
    if read.returncode != 0 or not read.stdout:
        raise RuntimeError(f"Could not read minted client cert at {p12_path}.")
    return read.stdout


def build_itak_package(name, host, username, port=ENROLL_PORT, ca_path=DEFAULT_CA_PATH):
    """
    Build an iTAK soft-cert package in memory -> (filename, bytes).

    Flat layout (iTAK requirement): config.pref, caCert.p12, clientCert.p12 all
    in the zip root. Mints (or silently reuses) a per-user client cert via
    makeCert.sh. Raises FileNotFoundError / ValueError / RuntimeError on failure.
    """
    if not ca_available(ca_path):
        raise FileNotFoundError(
            f"CA truststore not staged at {ca_path}. "
            "Run scripts/refresh_tak_cert.sh as root."
        )

    client_bytes = _mint_client_cert(username)
    with open(ca_path, "rb") as fh:
        ca_bytes = fh.read()

    package_name = _safe_name(f"{name}_iTAK_{username}", f"iTAK_{username}")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "config.pref", _itak_pref(name, host, port, CA_PASSWORD, CA_PASSWORD)
        )
        zf.writestr("caCert.p12", ca_bytes)
        zf.writestr("clientCert.p12", client_bytes)

    buf.seek(0)
    return (f"{package_name}.zip", buf.read())

