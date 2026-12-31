# SPDX-FileCopyrightText: Contributors to Hydra
# SPDX-License-Identifier: MIT
"""Authorization policy for what a config can ask Hydra to do.

See https://hydra.cc/docs/advanced/authorization/
"""

from hydra._internal.authorization import (
    LEGACY,
    UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
    AuthorizationPolicy,
    authorize_command,
    authorize_output_path,
    replace,
)

__all__ = [
    "AuthorizationPolicy",
    "LEGACY",
    "UNSAFE_DISABLE_AUTHORIZATION_CHECKS",
    "authorize_command",
    "authorize_output_path",
    "replace",
]
