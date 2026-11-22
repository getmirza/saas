"""
Test package. Runs before conftest imports the app.

Permissions are checked against ``<USSO_NAMESPACE>/<service>/<resource>``.
Production runs with ``USSO_NAMESPACE=finance``, so service keys carry
``manage:finance/*/*`` and the access tests assert exactly that. Pin it here so
the result does not depend on whether a local ``.env`` happens to set it.
"""

# ruff: file-ignore[non-empty-init-module] -- must run before conftest imports the app
import os

os.environ["USSO_NAMESPACE"] = "finance"
os.environ.setdefault("PROJECT_NAME", "saas")
