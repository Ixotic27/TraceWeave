"""Conservative explanations for common application-log error signatures."""
import re


RULES = (
    (
        "dependency_missing",
        "Dependency not found",
        re.compile(r"ModuleNotFoundError|No module named|Cannot find module|ERR_MODULE_NOT_FOUND", re.I),
        "The runtime could not load a package or module required by the application.",
        (
            "Check that the dependency is declared in the project manifest.",
            "Install dependencies in the same environment used to start the application.",
            "Confirm the import or package name matches the dependency.",
        ),
    ),
    (
        "port_in_use",
        "Port already in use",
        re.compile(r"EADDRINUSE|address already in use", re.I),
        "Another process may already be listening on the configured address and port.",
        (
            "Check which process owns the configured port and whether it is the expected service.",
            "Stop only a confirmed stale process, or configure this service to use another port.",
        ),
    ),
    (
        "connection_refused",
        "Connection refused",
        re.compile(r"ECONNREFUSED|connection refused", re.I),
        "The target host was reachable, but no service accepted the connection at that address and port.",
        (
            "Confirm the dependency is running and listening on the expected interface and port.",
            "Check the configured hostname, port, container networking, and service health.",
        ),
    ),
    (
        "connection_timeout",
        "Connection timed out",
        re.compile(r"ETIMEDOUT|\btimeout\b|timed out|time out|deadline exceeded", re.I),
        "The operation did not complete before its timeout; the dependency may be slow or unreachable.",
        (
            "Check dependency health, network reachability, and recent latency.",
            "Review timeout settings and retry behavior; avoid increasing timeouts without checking the cause.",
        ),
    ),
    (
        "connection_reset",
        "Connection reset",
        re.compile(r"ECONNRESET|connection reset by peer", re.I),
        "The remote side closed an established connection unexpectedly.",
        (
            "Check the remote service logs and health at the same time as this event.",
            "Review proxy, load-balancer, and keep-alive settings between the services.",
        ),
    ),
    (
        "permission_denied",
        "Permission denied",
        re.compile(r"PermissionError|EACCES|EPERM|permission denied", re.I),
        "The process was not permitted to access a file, directory, socket, or other resource.",
        (
            "Check the resource path and the account running the process.",
            "Grant only the specific access the service needs; do not default to running it as an administrator.",
        ),
    ),
    (
        "database_locked",
        "Database is locked",
        re.compile(r"database is locked|SQLITE_BUSY|deadlock detected", re.I),
        "A database operation could not proceed because another transaction or process held a conflicting lock.",
        (
            "Check for long-running transactions and concurrent writers.",
            "Review transaction boundaries and retry policy before changing database settings.",
        ),
    ),
    (
        "authentication_failed",
        "Authentication failed",
        re.compile(r"password authentication failed|authentication failed|access denied for user|invalid credentials", re.I),
        "A service rejected the supplied credentials or authentication exchange.",
        (
            "Confirm the configured secret is current and belongs to the intended environment.",
            "Check the identity's access policy; do not paste credentials into logs or tickets.",
        ),
    ),
    (
        "http_unauthorized",
        "HTTP 401: authentication required",
        re.compile(r"(?:HTTP(?:/\d(?:\.\d)?)?\s+401\b|status(?:_code)?\s*[:= ]\s*401\b)", re.I),
        "The request was not accepted because valid authentication was missing or rejected.",
        (
            "Check whether the request includes the expected authentication mechanism.",
            "Verify token expiry and audience without exposing the token value.",
        ),
    ),
    (
        "http_forbidden",
        "HTTP 403: access forbidden",
        re.compile(r"(?:HTTP(?:/\d(?:\.\d)?)?\s+403\b|status(?:_code)?\s*[:= ]\s*403\b)", re.I),
        "The request was understood, but the caller was not permitted to perform the operation.",
        (
            "Check the caller's role, resource ownership, and server-side authorization policy.",
            "Do not work around the denial by broadening permissions without confirming the requirement.",
        ),
    ),
    (
        "http_not_found",
        "HTTP 404: resource not found",
        re.compile(r"(?:HTTP(?:/\d(?:\.\d)?)?\s+404\b|status(?:_code)?\s*[:= ]\s*404\b)", re.I),
        "The requested route or resource was not found at the target service.",
        (
            "Check the request path, API version, and deployed route configuration.",
            "Confirm the client is calling the intended host and environment.",
        ),
    ),
    (
        "http_server_error",
        "HTTP 5xx: server error",
        re.compile(r"HTTP(?:/\d(?:\.\d)?)?\s+5\d\d\b|status(?:_code)?\s*[:= ]\s*5\d\d\b|Internal Server Error", re.I),
        "The server failed while handling the request; this status alone does not identify the root cause.",
        (
            "Inspect the server-side logs around the same request or trace ID.",
            "Check dependency health and recent deployments before retrying the operation.",
        ),
    ),
    (
        "tls_certificate",
        "TLS certificate validation failed",
        re.compile(r"certificate verify failed|CERTIFICATE_VERIFY_FAILED|unable to verify the first certificate", re.I),
        "The client could not validate the certificate presented by the remote service.",
        (
            "Check the certificate chain, hostname, and system trust store.",
            "Do not disable certificate verification as a workaround.",
        ),
    ),
    (
        "out_of_memory",
        "Memory limit exceeded",
        re.compile(r"out of memory|heap out of memory|MemoryError|ENOMEM", re.I),
        "The process or environment could not allocate the memory required for this operation.",
        (
            "Check memory usage and workload size around the event.",
            "Look for unbounded buffering or retained objects before increasing memory limits.",
        ),
    ),
    (
        "syntax_error",
        "Syntax or parse error",
        re.compile(r"SyntaxError|Unexpected token|invalid syntax", re.I),
        "The runtime or parser rejected source text or input as syntactically invalid.",
        (
            "Inspect the reported file, line, and column in the original log.",
            "Check recent edits and the input format expected by the parser.",
        ),
    ),
)


def diagnose(raw):
    text = raw.decode("utf-8", errors="replace")
    for rule_id, title, pattern, explanation, actions in RULES:
        if pattern.search(text):
            return {
                "status": "identified",
                "rule_id": rule_id,
                "title": title,
                "explanation": explanation,
                "recommended_actions": list(actions),
                "automated": False,
            }
    return {
        "status": "unrecognized",
        "rule_id": None,
        "title": "No known issue pattern",
        "explanation": "No built-in error signature matched this log. It may be informational, or require a rule specific to your framework or service.",
        "recommended_actions": [
            "Correlate this event with nearby logs using its timestamp, request ID, or trace ID.",
            "Check the affected service and its dependencies at the time of the event.",
            "Add a tested, service-specific diagnostic rule after confirming the root cause.",
        ],
        "automated": False,
    }
