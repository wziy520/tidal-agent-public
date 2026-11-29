"""Cross-service integration wiring (memory stack, fakes, adapters).

This package contains composition-root code only: it connects the six service
components with in-memory or fake adapters for local development and
end-to-end tests.  Domain and service business logic stays in its own package.
"""

from __future__ import annotations