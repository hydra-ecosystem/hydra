# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""Authorization policy for config sources, plugins and instantiated targets.

See https://hydra.cc/docs/advanced/authorization/
"""

from hydra._internal.authorization import (
    LEGACY,
    UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
    AuthorizationPolicy,
    replace,
)

__all__ = [
    "AuthorizationPolicy",
    "LEGACY",
    "UNSAFE_DISABLE_AUTHORIZATION_CHECKS",
    "replace",
]
