"""Inventory operations: upstream parsing, output models and services.

No MCP and no HTTP details here: services use :class:`ProtectedOperations`, which applies
the account gate, the operation budget, retries and pagination.
"""
