"""Pinned acceptance results of the shipped document mappings on the full source documents (spec U4, #42).

The acceptance spec runs the full OWASP ASVS 5.0.0 PDF (sha256 f3e9a2f1...d30c6) through `owasp-asvs-5.0.0-pdf`
and the full NIST SP 800-53B PDF (sha256 8a9dae90...e02fa) through `nist-sp800-53b-pdf`, and compares them with
the ASVS 5.0.0 JSON release and NIST's sp800-53b-control-baselines.xlsx (sha256 0b6c2bfe...50335). The unit
specs check the excerpts' share of these lists. Any change in either direction fails a spec.

Measured on 2026-11-27 with Docling 2.148.0, docling-parse 7.24.2 and pypdfium2 5.14.0, by simulating each
mapping's table and heading rules by hand on the probe's repaired layout elements (`extract_elements` output):
    uv run python -I /tmp/p3probe/scripts/pin_expectations.py STATS > CONSTANTS (probe scratch script, not committed)

Comparison rules: both sides get the mapping's declared folds (ASVS: whitespace, quotes, dashes; SP 800-53B:
whitespace, dashes; whitespace is Go's strings.Fields joined by one space). The oracle side also has Markdown
backslash escapes removed. A pinned value is the PDF side's exact text after the mapping's folds; `None` means the
PDF cell is blank, so the mapping sets no property.
"""

# Input: /tmp/p3probe/out/asvs_pdfium.elements.json (ASVS PDF converted with PyPdfiumDocumentBackend).
# IDs of the JSON that the mapping cannot read: Docling scrambles the table of V11.5.1 and V11.5.2 on page 75 (an ID
# inside the description cell, the other in the Level column). They are V11.5's only requirements, so V11.5 is left
# with no readable rows and is removed with a `heading` dropped entry (crosscodex rejects a childless group). The
# other 343 requirements and 96 groups are found.
ASVS_LOST_IDS: frozenset[str] = frozenset({"V11.5", "V11.5.1", "V11.5.2"})

# Input: /tmp/p3probe/out/asvs_pdfium.elements.json (ASVS PDF converted with PyPdfiumDocumentBackend).
# Requirements whose `level` differs from the JSON's `L`: 11.3.2's level merged into its description cell.
ASVS_LEVEL_EXCEPTIONS: dict[str, str | None] = {"V11.3.2": None}

# Input: /tmp/p3probe/out/asvs_pdfium.elements.json (ASVS PDF converted with PyPdfiumDocumentBackend).
# Requirements whose text differs from the JSON's Description: mostly spaces the PDF text layer lacks or adds next to
# quotes, 1.2.8's dash, and 11.3.2's merged level.
ASVS_TEXT_EXCEPTIONS: dict[str, str] = {
    "V1.2.8": (
        'Verify that LaTeX processors are configured securely (such as not using the "- '
        'shell-escape"flag) and an allowlist of commands is used to prevent LaTeX injection attacks.'
    ),
    "V1.2.10": (
        "Verify that the application is protected against CSV and Formula Injection. The application "
        "must follow the escaping rules defined in RFC 4180 sections 2.6 and 2.7 when exporting CSV "
        "content. Additionally, when exporting to CSV or other spreadsheet formats (such as XLS, XLSX, "
        "or ODF), special characters (including '=', '+', '-', '@', '\\t'(tab), and '\\0'(null character)) "
        "must be escaped with a single quote if they appear as the first character in a field value."
    ),
    "V3.3.1": (
        "Verify that cookies have the 'Secure'attribute set, and if the '__Host-'prefix is not used for "
        "the cookie name, the '__Secure-'prefix must be used for the cookie name."
    ),
    "V3.3.2": (
        "Verify that each cookie's 'SameSite'attribute value is set according to the purpose of the "
        "cookie, to limit exposure to user interface redress attacks and browser-based request forgery "
        "attacks, commonly known as cross-site request forgery (CSRF)."
    ),
    "V3.3.3": (
        "Verify that cookies have the '__Host-'prefix for the cookie name unless they are explicitly "
        "designed to be shared with other hosts."
    ),
    "V3.3.4": (
        "Verify that if the value of a cookie is not meant to be accessible to client-side scripts (such "
        "as a session token), the cookie must have the 'HttpOnly' attribute set and the same value (e. "
        "g. session token) must only be transferred to the client via the 'Set-Cookie'header field."
    ),
    "V3.4.2": (
        "Verify that the Cross-Origin Resource Sharing (CORS) Access-Control-Allow-Origin header field "
        "is a fixed value by the application, or if the Origin HTTP request header field value is used, "
        "it is validated against an allowlist of trusted origins. When 'Access-Control-Allow-Origin: "
        "*'needs to be used, verify that the response does not include any sensitive information."
    ),
    "V3.4.3": (
        "Verify that HTTP responses include a Content-Security-Policy response header field which "
        "defines directives to ensure the browser only loads and executes trusted content or resources, "
        "in order to limit execution of malicious JavaScript. As a minimum, a global policy must be used "
        "which includes the directives object-src 'none'and base-uri 'none'and defines either an "
        "allowlist or uses nonces or hashes. For an L3 application, a per-response policy with nonces or "
        "hashes must be defined."
    ),
    "V3.4.4": (
        "Verify that all HTTP responses contain an 'X-Content-Type-Options: nosniff' header field. This "
        "instructs browsers not to use content sniffing and MIME type guessing for the given response, "
        "and to require the response's Content-Type header field value to match the destination "
        "resource. For example, the response to a request for a style is only accepted if the response ' "
        "s Content-Type is 'text/css'. This also enables the use of the Cross-Origin Read Blocking "
        "(CORB) functionality by the browser."
    ),
    "V3.4.5": (
        "Verify that the application sets a referrer policy to prevent leakage of technically sensitive "
        "data to third-party services via the 'Referer'HTTP request header field. This can be done using "
        "the Referrer-Policy HTTP response header field or via HTML element attributes. Sensitive data "
        "could include path and query data in the URL, and for internal non-public applications also the "
        "hostname."
    ),
    "V3.5.2": (
        "Verify that, if the application relies on the CORS preflight mechanism to prevent disallowed "
        "cross-origin use of sensitive functionality, it is not possible to call the functionality with "
        "a request which does not trigger a CORS-preflight request. This may require checking the values "
        "of the 'Origin' and 'Content-Type'request header fields or using an extra header field that is "
        "not a CORS-safelisted header-field."
    ),
    "V3.5.3": (
        "Verify that HTTP requests to sensitive functionality use appropriate HTTP methods such as POST, "
        'PUT, PATCH, or DELETE, and not methods defined by the HTTP specification as "safe"such as HEAD, '
        "OPTIONS, or GET. Alternatively, strict validation of the Sec-Fetch-* request header fields can "
        "be used to ensure that the request did not originate from an inappropriate cross-origin call, a "
        "navigation request, or a resource load (such as an image source) where this is not expected."
    ),
    "V6.2.7": (
        'Verify that "paste"functionality, browser password helpers, and external password managers are permitted.'
    ),
    "V6.4.2": (
        'Verify that password hints or knowledge-based authentication (so-called " secret questions") are not present.'
    ),
    "V6.8.1": (
        "Verify that, if the application supports multiple identity providers (IdPs), the user ' s "
        "identity cannot be spoofed via another supported identity provider (eg. by using the same user "
        "identifier). The standard mitigation would be for the application to register and identify the "
        "user using a combination of the IdP ID (serving as a namespace) and the user's ID in the IdP."
    ),
    "V6.8.4": (
        "Verify that, if an application uses a separate Identity Provider (IdP) and expects specific "
        "authentication strength, methods, or recentness for specific functions, the application "
        "verifies this using the information returned by the IdP. For example, if OIDC is used, this "
        "might be achieved by validating ID Token claims such as 'acr' , ' amr ' , and 'auth_time'(if "
        "present). If the IdP does not provide this information, the application must have a documented "
        "fallback approach that assumes that the minimum strength authentication mechanism was used (for "
        "example, single-factor authentication using username and password)."
    ),
    "V8.3.3": (
        "Verify that access to an object is based on the originating subject's (e.g. consumer's) "
        "permissions, not on the permissions of any intermediary or service acting on their behalf. For "
        "example, if a consumer calls a web service using a self-contained token for authentication, and "
        "the service then requests data from a different service, the second service will use the "
        "consumer ' s token, rather than a machine-to-machine token from the first service, to make "
        "permission decisions."
    ),
    "V9.1.2": (
        "Verify that only algorithms on an allowlist can be used to create and verify self-contained "
        "tokens, for a given context. The allowlist must include the permitted algorithms, ideally only "
        "either symmetric or asymmetric algorithms, and must not include the 'None'algorithm. If both "
        "symmetric and asymmetric must be supported, additional controls will be needed to prevent key "
        "confusion."
    ),
    "V9.1.3": (
        "Verify that key material that is used to validate self-contained tokens is from trusted "
        "pre-configured sources for the token issuer, preventing attackers from specifying untrusted "
        "sources and keys. For JWTs and other JWS structures, headers such as 'jku', 'x5u', and "
        "'jwk'must be validated against an allowlist of trusted sources."
    ),
    "V9.2.1": (
        "Verify that, if a validity time span is present in the token data, the token and its content "
        "are accepted only if the verification time is within this validity time span. For example, for "
        "JWTs, the claims 'nbf'and 'exp'must be verified."
    ),
    "V10.1.2": (
        "Verify that the client only accepts values from the authorization server (such as the "
        "authorization code or ID Token) if these values result from an authorization flow that was "
        "initiated by the same user agent session and transaction. This requires that client-generated "
        "secrets, such as the proof key for code exchange (PKCE) 'code_verifier', 'state'or OIDC "
        "'nonce', are not guessable, are specific to the transaction, and are securely bound to both the "
        "client and the user agent session in which the transaction was started."
    ),
    "V10.2.1": (
        "Verify that, if the code flow is used, the OAuth client has protection against browser-based "
        "request forgery attacks, commonly known as cross-site request forgery (CSRF), which trigger "
        "token requests, either by using proof key for code exchange (PKCE) functionality or checking "
        "the 'state'parameter that was sent in the authorization request."
    ),
    "V10.2.2": (
        "Verify that, if the OAuth client can interact with more than one authorization server, it has a "
        "defense against mix-up attacks. For example, it could require that the authorization server "
        "return the 'iss'parameter value and validate it in the authorization response and the token "
        "response."
    ),
    "V10.3.1": (
        "Verify that the resource server only accepts access tokens that are intended for use with that "
        "service (audience). The audience may be included in a structured access token (such as the "
        "'aud'claim in JWT), or it can be checked using the token introspection endpoint."
    ),
    "V10.3.2": (
        "Verify that the resource server enforces authorization decisions based on claims from the "
        "access token that define delegated authorization. If claims such as 'sub' , ' scope ' , and "
        "'authorization_details'are present, they must be part of the decision."
    ),
    "V10.3.3": (
        "Verify that if an access control decision requires identifying a unique user from an access "
        "token (JWT or related token introspection response), the resource server identifies the user "
        "from claims that cannot be reassigned to other users. Typically, it means using a combination "
        "of 'iss'and 'sub'claims."
    ),
    "V10.3.4": (
        "Verify that, if the resource server requires specific authentication strength, methods, or "
        "recentness, it verifies that the presented access token satisfies these constraints. For "
        "example, if present, using the OIDC 'acr', 'amr'and ' auth_time'claims respectively."
    ),
    "V10.4.4": (
        "Verify that for a given client, the authorization server only allows the usage of grants that "
        "this client needs to use. Note that the grants 'token'(Implicit flow) and 'password'(Resource "
        "Owner Password Credentials flow) must no longer be used."
    ),
    "V10.4.6": (
        "Verify that, if the code grant is used, the authorization server mitigates authorization code "
        "interception attacks by requiring proof key for code exchange (PKCE). For authorization "
        "requests, the authorization server must require a valid 'code_challenge'value and must not "
        "accept a ' code_challenge_method'value of 'plain'. For a token request, it must require "
        "validation of the 'code_verifier'parameter."
    ),
    "V10.4.12": (
        "Verify that for a given client, the authorization server only allows the ' response_mode'value "
        "that this client needs to use. For example, by having the authorization server validate this "
        "value against the expected values or by using pushed authorization request (PAR) or JWT-secured "
        "Authorization Request (JAR)."
    ),
    "V10.4.13": "Verify that grant type 'code'is always used together with pushed authorization requests (PAR).",
    "V10.4.16": (
        "Verify that the client is confidential and the authorization server requires the use of strong "
        "client authentication methods (based on public-key cryptography and resistant to replay "
        "attacks), such as mutual TLS ( ' tls_client_auth' , ' self_signed_tls_client_auth') or private "
        "key JWT ( ' private_key_jwt')."
    ),
    "V10.5.1": (
        "Verify that the client (as the relying party) mitigates ID Token replay attacks. For example, "
        "by ensuring that the 'nonce'claim in the ID Token matches the ' nonce ' value sent in the "
        "authentication request to the OpenID Provider (in OAuth2 refereed to as the authorization "
        "request sent to the authorization server)."
    ),
    "V10.5.2": (
        "Verify that the client uniquely identifies the user from ID Token claims, usually the "
        "'sub'claim, which cannot be reassigned to other users (for the scope of an identity provider)."
    ),
    "V10.5.4": (
        "Verify that the client validates that the ID Token is intended to be used for that client "
        "(audience) by checking that the 'aud'claim from the token is equal to the 'client_id'value for "
        "the client."
    ),
    "V10.5.5": (
        "Verify that, when using OIDC back-channel logout, the relying party mitigates denial of service "
        "through forced logout and cross-JWT confusion in the logout flow. The client must verify that "
        "the logout token is correctly typed with a value of 'logout+jwt', contains the 'event'claim "
        "with the correct member name, and does not contain a 'nonce'claim. Note that it is also "
        "recommended to have a short expiration (e.g., 2 minutes)."
    ),
    "V10.6.1": (
        "Verify that the OpenID Provider only allows values 'code', 'ciba', 'id_token', or ' id_token "
        "code'for response mode. Note that 'code'is preferred over ' id_token code'(the OIDC Hybrid "
        "flow), and 'token'(any Implicit flow) must not be used."
    ),
    "V11.2.4": (
        "Verify that all cryptographic operations are constant-time, with no ' short-circuit'operations "
        "in comparisons, calculations, or returns, to avoid leaking information."
    ),
    "V11.3.2": "Verify that only approved ciphers and modes such as AES with GCM are used. 1",
    "V15.1.5": (
        'Verify that application documentation highlights parts of the application where "dangerous '
        'functionality"is being used.'
    ),
    "V15.2.5": (
        "Verify that the application implements additional protections around parts of the application "
        'which are documented as containing "dangerous functionality"or using third-party libraries '
        'considered to be "risky components " . This could include techniques such as sandboxing, '
        "encapsulation, containerization or network level isolation to delay and deter attackers who "
        "compromise one part of an application from pivoting elsewhere in the application."
    ),
    "V16.3.2": (
        "Verify that failed authorization attempts are logged. For L3, this must include logging all "
        "authorization decisions, including logging when sensitive data is accessed (without logging the "
        "sensitive data itself )."
    ),
    "V16.5.4": (
        'Verify that a "last resort"error handler is defined which will catch all unhandled exceptions. '
        "This is both to avoid losing error details that must go to log files and to ensure that an "
        "error does not take down the entire application process, leading to a loss of availability."
    ),
    "V17.2.6": (
        'Verify that the media server is not susceptible to the "ClientHello"Race Condition '
        "vulnerability in Datagram Transport Layer Security (DTLS) by checking if the media server is "
        "publicly known to be vulnerable or by performing the race condition test."
    ),
}

# Input: /tmp/p3probe/out/nist53b_default.elements.json (SP 800-53B PDF converted with the default backend).
# xlsx IDs the mapping cannot read, at the pinned Docling: IA-2(6) (Docling places its ID in the baseline cells,
# outside the ID column), and SC-45(1) and SC-45(2) (Docling merges their two rows into one). The other 1186 IDs
# are found, with no extras. The page-51 PM table, which Docling reads at 5 columns, is read by the second table
# shape of the mapping.
NIST53B_LOST_IDS: frozenset[str] = frozenset({"IA-2(6)", "SC-45(1)", "SC-45(2)"})

# Input: /tmp/p3probe/out/nist53b_default.elements.json (SP 800-53B PDF converted with the default backend).
# Body rows reading `CONTROL NUMBER` in the ID column: the second header row of the four header_rows=1 parts
# (pages 34, 36, 43, 50). Each is a `row` dropped entry with the cause `rejoin_header`.
NIST53B_LEAKED_HEADER_ROWS = 4

# Input: /tmp/p3probe/out/nist53b_default.elements.json (SP 800-53B PDF converted with the default backend).
# Titles that differ case-insensitively from the xlsx name. An enhancement's oracle title is the xlsx name after
# its first `|` ("Account Management | Disable Accounts" -> "Disable Accounts"); a base control's is the whole name.
NIST53B_TITLE_EXCEPTIONS: dict[str, str] = {
    "AC-13": "Supervision and Review-Access Control",
    "CM-7(4)": "UNAUTHORIZED SOFTWARE - DENY-BY-EXCEPTION",
    "CM-7(5)": "AUTHORIZED SOFTWARE - ALLOW-BY-EXCEPTION",
    "CP-9(7)": "DUAL AUTHORIZATION FOR DELETION OR DESTRUCTION",
    "IA-2(7)": "NETWORK ACCESS TO NON-PRIVILEGED ACCOUNTS - SEPARATE DEVICE",
    "IA-8(2)": "ACCEPTANCE OF EXTERNAL AUTHENTICATORS USE OF PRODUCTS",
    "IA-8(3)": "FICAM-APPROVED",
    "IR-10": "Integrated Information Security Analysis Team",
    "MA-4(2)": "DOCUMENT NONLOCAL MAINTENANCE",
    "PE-2(1)": "ACCESS BY POSITION AND ROLE",
    "PE-12(1)": "ESSENTIAL MISSIONS AND BUSINESS FUNCTIONS",
    "PE-19(1)": "NATIONAL EMISSIONS POLICIES AND PROCEDURES",
    "PS-3(3)": "INFORMATION REQUIRING SPECIAL PROTECTION MEASURES",
    "SA-10(2)": "ALTERNATIVE CONFIGURATION MANAGEMENT PROCESSES",
    "SA-12(1)": "ACQUISITION STRATEGIES, TOOLS, AND METHODS",
    "SC-34(2)": "INTEGRITY PROTECTION AND READ-ONLY MEDIA",
}

# Input: /tmp/p3probe/out/nist53b_default.elements.json (SP 800-53B PDF converted with the default backend).
# Baseline properties (privacy_baseline, low, moderate, high) that differ from the xlsx; only the differing
# properties are listed. A withdrawn control's oracle baseline is its xlsx withdrawal text in all four properties.
# Withdrawn rows listed here have that text split over cells or without its final period; the others are
# PM-1 to PM-27 (their shape leaves low, moderate and high unread: the publication prints one block cell across
# them) and PM-28 to PM-32 and PT-* (notes spread over cells), AT-2(2) (`X`), and column shifts.
NIST53B_BASELINE_EXCEPTIONS: dict[str, dict[str, str | None]] = {
    "AC-4(16)": {"privacy_baseline": "W: Incorporated", "low": None, "moderate": "into AC-4.", "high": None},
    "AC-4(18)": {"privacy_baseline": "W:", "low": "Incorporated", "moderate": "into AC-16.", "high": None},
    "AC-15": {"privacy_baseline": None, "low": "W: Incorporated into", "moderate": "MP-3.", "high": None},
    "AC-17(5)": {"privacy_baseline": None, "low": "W: Incorporated", "moderate": "into SI-4.", "high": None},
    "AT-2(2)": {"low": "X"},
    "AU-6(2)": {
        "privacy_baseline": "W: Incorporated into SI-4.",
        "low": "W: Incorporated into SI-4.",
        "moderate": "W: Incorporated into SI-4.",
        "high": "W: Incorporated into SI-4.",
    },
    "AU-10(5)": {
        "privacy_baseline": "W: Incorporated into SI-7.",
        "low": "W: Incorporated into SI-7.",
        "moderate": "W: Incorporated into SI-7.",
        "high": "W: Incorporated into SI-7.",
    },
    "AU-15": {"low": None, "moderate": None, "high": None},
    "CA-3(5)": {"privacy_baseline": "W:", "low": "Incorporated into", "moderate": "SC-7(5).", "high": None},
    "CM-5(1)": {"privacy_baseline": "x", "high": None},
    "IA-4(3)": {
        "privacy_baseline": "W: Incorporated into IA-12(2).",
        "low": "W: Incorporated into IA-12(2).",
        "moderate": "W: Incorporated into IA-12(2).",
        "high": "W: Incorporated into IA-12(2).",
    },
    "IA-4(7)": {
        "privacy_baseline": "W: Incorporated into IA-12(4).",
        "low": "W: Incorporated into IA-12(4).",
        "moderate": "W: Incorporated into IA-12(4).",
        "high": "W: Incorporated into IA-12(4).",
    },
    "IA-5(3)": {
        "privacy_baseline": "W: Incorporated into IA-12(4).",
        "low": "W: Incorporated into IA-12(4).",
        "moderate": "W: Incorporated into IA-12(4).",
        "high": "W: Incorporated into IA-12(4).",
    },
    "IA-5(11)": {
        "privacy_baseline": "W: Incorporated into IA-2(1) and IA- 2(2).",
        "low": "W: Incorporated into IA-2(1) and IA- 2(2).",
        "moderate": "W: Incorporated into IA-2(1) and IA- 2(2).",
        "high": "W: Incorporated into IA-2(1) and IA- 2(2).",
    },
    "IR-9(1)": {
        "privacy_baseline": "W: Incorporated into IR-9.",
        "low": "W: Incorporated into IR-9.",
        "moderate": "W: Incorporated into IR-9.",
        "high": "W: Incorporated into IR-9.",
    },
    "MP-2(1)": {
        "privacy_baseline": "W: Incorporated into MP-4(2).",
        "low": "W: Incorporated into MP-4(2).",
        "moderate": "W: Incorporated into MP-4(2).",
        "high": "W: Incorporated into MP-4(2).",
    },
    "PE-13(3)": {
        "privacy_baseline": "W: Incorporated into PE-13(2).",
        "low": "W: Incorporated into PE-13(2).",
        "moderate": "W: Incorporated into PE-13(2).",
        "high": "W: Incorporated into PE-13(2).",
    },
    "PM-1": {"low": None, "moderate": None, "high": None},
    "PM-2": {"low": None, "moderate": None, "high": None},
    "PM-3": {"low": None, "moderate": None, "high": None},
    "PM-4": {"low": None, "moderate": None, "high": None},
    "PM-5": {"low": None, "moderate": None, "high": None},
    "PM-5(1)": {"low": None, "moderate": None, "high": None},
    "PM-6": {"low": None, "moderate": None, "high": None},
    "PM-7": {"low": None, "moderate": None, "high": None},
    "PM-7(1)": {"low": None, "moderate": None, "high": None},
    "PM-8": {"low": None, "moderate": None, "high": None},
    "PM-9": {"low": None, "moderate": None, "high": None},
    "PM-10": {"low": None, "moderate": None, "high": None},
    "PM-11": {"low": None, "moderate": None, "high": None},
    "PM-12": {"low": None, "moderate": None, "high": None},
    "PM-13": {"low": None, "moderate": None, "high": None},
    "PM-14": {"low": None, "moderate": None, "high": None},
    "PM-15": {"low": None, "moderate": None, "high": None},
    "PM-16": {"low": None, "moderate": None, "high": None},
    "PM-16(1)": {"low": None, "moderate": None, "high": None},
    "PM-17": {"low": None, "moderate": None, "high": None},
    "PM-18": {"low": None, "moderate": None, "high": None},
    "PM-19": {"low": None, "moderate": None, "high": None},
    "PM-20": {"low": None, "moderate": None, "high": None},
    "PM-20(1)": {"low": None, "moderate": None, "high": None},
    "PM-21": {"low": None, "moderate": None, "high": None},
    "PM-22": {"low": None, "moderate": None, "high": None},
    "PM-23": {"low": None, "moderate": None, "high": None},
    "PM-24": {"low": None, "moderate": None, "high": None},
    "PM-25": {"low": None, "moderate": None, "high": None},
    "PM-26": {"low": None, "moderate": None, "high": None},
    "PM-27": {"low": None, "moderate": None, "high": None},
    "PM-28": {"low": None, "moderate": None, "high": None},
    "PM-29": {"low": None, "moderate": None, "high": None},
    "PM-30": {"low": None, "moderate": None, "high": None},
    "PM-30(1)": {"low": None, "moderate": None, "high": None},
    "PM-31": {"low": None, "moderate": None, "high": None},
    "PM-32": {"low": None, "moderate": None, "high": None},
    "PT-1": {"low": None, "moderate": None, "high": None},
    "PT-2": {"low": None, "moderate": "Processing Transparency allocated to control based criteria", "high": None},
    "PT-2(1)": {"low": None, "moderate": None, "high": None},
    "PT-2(2)": {"low": None, "moderate": None, "high": None},
    "PT-3": {"low": None, "moderate": None, "high": None},
    "PT-3(1)": {"low": None, "moderate": "Personally Identifiable", "high": "Personally Identifiable"},
    "PT-3(2)": {"low": "and", "moderate": "Information", "high": "controls"},
    "PT-4": {"low": "are", "moderate": "not the", "high": "not the"},
    "PT-4(1)": {"low": None, "moderate": "security baselines.", "high": "security baselines."},
    "PT-4(2)": {"low": None, "moderate": "Privacy baseline controls are", "high": None},
    "PT-4(3)": {"low": None, "moderate": "selected on the selection defined in", "high": None},
    "PT-5": {"low": None, "moderate": "Section 2.2.", "high": None},
    "PT-5(1)": {"low": None, "moderate": None, "high": None},
    "PT-5(2)": {"low": None, "moderate": None, "high": None},
    "PT-6": {"low": None, "moderate": None, "high": None},
    "PT-6(1)": {"low": None, "moderate": None, "high": None},
    "PT-6(2)": {"low": None, "moderate": None, "high": None},
    "PT-7": {"low": None, "moderate": None, "high": None},
    "PT-7(1)": {"low": None, "moderate": None, "high": None},
    "PT-7(2)": {"low": None, "moderate": None, "high": None},
    "PT-8": {"low": None, "moderate": None, "high": None},
    "RA-4": {
        "privacy_baseline": "W: Incorporated into RA-3.",
        "low": "W: Incorporated into RA-3.",
        "moderate": "W: Incorporated into RA-3.",
        "high": "W: Incorporated into RA-3.",
    },
    "RA-5(9)": {
        "privacy_baseline": "W: Incorporated into CA-8.",
        "low": "W: Incorporated into CA-8.",
        "moderate": "W: Incorporated into CA-8.",
        "high": "W: Incorporated into CA-8.",
    },
    "SA-12": {
        "privacy_baseline": "W: Moved to SR Family.",
        "low": "W: Moved to SR Family.",
        "moderate": "W: Moved to SR Family.",
        "high": "W: Moved to SR Family.",
    },
    "SA-15(4)": {"privacy_baseline": "W:", "low": "Incorporated", "moderate": "into SA-11(2).", "high": None},
    "SA-21(1)": {
        "privacy_baseline": "Incorporated into SA-21.",
        "low": "Incorporated into SA-21.",
        "moderate": "Incorporated into SA-21.",
        "high": "Incorporated into SA-21.",
    },
    "SA-22": {"privacy_baseline": "x", "low": None},
    "SC-4(1)": {"privacy_baseline": None, "low": "W: Incorporated", "moderate": "into SC-4.", "high": None},
    "SC-7(1)": {"privacy_baseline": None, "low": "W: Incorporated", "moderate": "into SC-7.", "high": None},
    "SC-7(2)": {"privacy_baseline": None, "low": "W: Incorporated", "moderate": "into SC-7.", "high": None},
    "SC-7(6)": {"privacy_baseline": None, "low": "W: Incorporated", "moderate": "into SC-7(18).", "high": None},
    "SC-14": {
        "privacy_baseline": "W: Incorporated into AC-2, AC-3, AC- 5, SI-3, SI-4, SI-5, SI-7, and SI-10.",
        "low": "W: Incorporated into AC-2, AC-3, AC- 5, SI-3, SI-4, SI-5, SI-7, and SI-10.",
        "moderate": "W: Incorporated into AC-2, AC-3, AC- 5, SI-3, SI-4, SI-5, SI-7, and SI-10.",
        "high": "W: Incorporated into AC-2, AC-3, AC- 5, SI-3, SI-4, SI-5, SI-7, and SI-10.",
    },
    "SC-15": {"privacy_baseline": "x", "low": None},
    "SC-33": {"privacy_baseline": "W: Incorporated into", "low": "SC-8.", "moderate": "SC-8.", "high": "SC-8."},
    "SC-34(3)": {"privacy_baseline": "W: Moved", "low": "to SC-51.", "moderate": None, "high": None},
    "SI-6(1)": {"privacy_baseline": "W:", "low": "Incorporated", "moderate": "into SI-6.", "high": None},
    "SI-7(4)": {"privacy_baseline": "W:", "low": "Incorporated", "moderate": "into SR-9.", "high": None},
    "SI-7(13)": {"privacy_baseline": "W: Moved", "low": "to", "moderate": "CM-7(7).", "high": None},
    "SI-7(14)": {"privacy_baseline": "W: Moved", "low": "to", "moderate": "CM-7(8).", "high": None},
    "SI-8(1)": {"privacy_baseline": "W:", "low": "Incorporated", "moderate": "into PL-9.", "high": None},
    "SI-9": {
        "privacy_baseline": "W: Incorporated into AC-2, AC-3, AC- 5, and",
        "low": "AC-6.",
        "moderate": "W: Incorporated into AC-2, AC-3, AC- 5, and",
        "high": "W: Incorporated into AC-2, AC-3, AC- 5, and",
    },
}
