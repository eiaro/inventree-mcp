"""Remote access: authenticated Streamable HTTP transport.

``settings`` (configuration), ``tokens`` (provider-neutral JWT access-token validation) and
``app`` (the ASGI application and its HTTP safeguards). The inventory layers are unchanged:
the same tools, access gate, allowlist and operation budgets serve stdio and HTTP.
"""
