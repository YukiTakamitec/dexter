"""timesfm: TimesFM時系列基盤モデルのブリッジパッケージ."""

from .bridge import TimesFMBridge, forecast, is_available

__all__ = ["TimesFMBridge", "forecast", "is_available"]
