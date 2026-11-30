"""CompanyStack API client: UK company data from Companies House.

.. code-block:: python

    from companystack import CompanyStack

    cs = CompanyStack()  # reads COMPANYSTACK_API_KEY
    print(cs.get_company("00445790")["company_name"])
"""
from ._base import (
    DEFAULT_BASE_URL,
    APIConnectionError,
    AuthenticationError,
    CompanyStackError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ServerError,
    ValidationError,
)
from ._generated import *  # noqa: F401,F403  (models: Company, HealthScore, …)
from ._generated import API_VERSION, AsyncCompanyStack, CompanyStack
from ._version import __version__

__all__ = [
    "CompanyStack",
    "AsyncCompanyStack",
    "API_VERSION",
    "DEFAULT_BASE_URL",
    "CompanyStackError",
    "ValidationError",
    "AuthenticationError",
    "PermissionDeniedError",
    "NotFoundError",
    "ConflictError",
    "RateLimitError",
    "ServerError",
    "APIConnectionError",
    "__version__",
]
