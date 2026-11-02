"""Configuration package for the arbitrage execution demo.

The strict offline config is the only thing re-exported here; the command's
service composition and Telegram formatters live in
:mod:`script.arb_exec.__main__`.
"""

from script.arb_exec.config import (
    ArbExecConfig,
    ConfigError,
    ResolvedArbExec,
    load_config,
    resolve,
)

__all__ = ["ArbExecConfig", "ConfigError", "ResolvedArbExec", "load_config", "resolve"]
