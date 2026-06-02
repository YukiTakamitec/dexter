"""timesfm_bridge: TimesFM時系列基盤モデルのPythonブリッジ.

google-research/timesfm (TimesFM 2.5-200M) を呼び出し、
DCF・valuation・エネマネ・plan-forge 数値計画に時系列予測を提供する。

機能:
  - 点予測 + 分位数予測 (P10/P50/P90) のゼロショット生成
  - 入力: 時系列数値リスト + 頻度指定 (D/W/M/Q/Y)
  - 出力: {point_forecast, quantiles, metadata}

インストール:
  pip install timesfm
  # または: pip install timesfm[cpu] / pip install timesfm[gpu]

モデル:
  google/timesfm-2.5-200m-pytorch (Hugging Face)
  - 200Mパラメータ
  - 最大コンテキスト: 2048タイムステップ
  - ゼロショット: 学習不要、そのまま予測可能
  - 分位数: P10/P50/P90 (デフォルト)

Wave 6: TimesFM bridge (C2 + D2)
"""

from __future__ import annotations

import math
import warnings
from typing import Optional


_TIMESFM_AVAILABLE = False
_TIMESFM_VERSION = None

try:
    import timesfm  # type: ignore
    _TIMESFM_AVAILABLE = True
    _TIMESFM_VERSION = getattr(timesfm, "__version__", "unknown")
except ImportError:
    pass


class TimesFMBridge:
    """TimesFM モデルのブリッジクラス.

    モデルのロードはシングルトンで遅延初期化する。
    TimesFM が未インストールの場合は統計的フォールバックを使用する。
    """

    _model = None  # シングルトンキャッシュ

    def __init__(self, quantile_levels: Optional[list[float]] = None):
        self.quantile_levels = quantile_levels or [0.1, 0.5, 0.9]

    def is_available(self) -> bool:
        """TimesFM が利用可能かどうかを確認する."""
        return _TIMESFM_AVAILABLE

    def _load_model(self):
        """モデルを遅延ロードする."""
        if TimesFMBridge._model is not None:
            return TimesFMBridge._model

        if not _TIMESFM_AVAILABLE:
            raise RuntimeError(
                "TimesFM is not installed. Run: pip install timesfm\n"
                "See: https://github.com/google-research/timesfm"
            )

        # TimesFM 2.5-200M をロード (v2.5 API)
        # 旧API (v1/v2.0): timesfm.TimesFm(hparams=..., checkpoint=...) → v2.5で廃止
        import timesfm  # type: ignore
        model = timesfm.TimesFM_2p5_200M_torch.from_pretrained(
            "google/timesfm-2.5-200m-pytorch"
        )
        TimesFMBridge._model = model
        return model

    def predict(
        self,
        values: list[float],
        horizon: int = 8,
        frequency: str = "M",
        context_length: Optional[int] = None,
    ) -> dict:
        """時系列データの将来予測を生成する.

        Args:
            values:         過去の時系列データ（数値リスト、古い順）
            horizon:        予測ステップ数
            frequency:      "D"=日次 / "W"=週次 / "M"=月次 / "Q"=四半期 / "Y"=年次
            context_length: 使用するコンテキスト長（省略時はデータ全長）

        Returns:
            {
                "point_forecast": list[float],     # 点予測 (中央値)
                "quantiles": {
                    "p10": list[float],            # 10th パーセンタイル
                    "p50": list[float],            # 50th パーセンタイル (= point_forecast)
                    "p90": list[float],            # 90th パーセンタイル
                },
                "horizon": int,
                "frequency": str,
                "model": str,
                "fallback_used": bool,             # TimesFM未利用時はTrue
                "context_length_used": int,
            }
        """
        if not values:
            raise ValueError("values must not be empty")

        # コンテキスト長の決定
        ctx_len = context_length or len(values)
        ctx_len = min(ctx_len, len(values), 16000)  # TimesFM v2.5最大コンテキスト (2048→16000)
        series = values[-ctx_len:]

        if _TIMESFM_AVAILABLE:
            return self._predict_timesfm(series, horizon, frequency, ctx_len)
        else:
            warnings.warn(
                "TimesFM not available. Using statistical fallback (ETS-like trend extrapolation). "
                "Install with: pip install timesfm",
                stacklevel=2,
            )
            return self._predict_fallback(series, horizon, frequency)

    def _predict_timesfm(
        self, series: list[float], horizon: int, frequency: str, ctx_len: int
    ) -> dict:
        """TimesFM v2.5 による予測.

        v2.5 API変更点:
          - freq引数は廃止（v1/v2.0の freq=[0/1/2] は使わない）
          - コンテキスト長は最大16,000トークンに拡張
          - model.forecast(horizon=N, inputs=[array]) に統一
        """
        import numpy as np  # type: ignore

        model = self._load_model()
        input_array = np.array(series, dtype=np.float32)

        # v2.5 API: freq引数なし、horizon と inputs のみ
        point_forecast, quantile_forecast = model.forecast(
            horizon=horizon,
            inputs=[input_array],
        )

        pf = point_forecast[0][:horizon].tolist()
        qf = quantile_forecast[0][:horizon, :]

        return {
            "point_forecast": pf,
            "quantiles": {
                "p10": qf[:, 0].tolist(),
                "p50": qf[:, 1].tolist(),
                "p90": qf[:, 2].tolist(),
            },
            "horizon": horizon,
            "frequency": frequency,
            "model": f"google/timesfm-2.5-200m-pytorch (v{_TIMESFM_VERSION})",
            "fallback_used": False,
            "context_length_used": ctx_len,
        }

    def _predict_fallback(
        self, series: list[float], horizon: int, frequency: str
    ) -> dict:
        """TimesFM未利用時の統計的フォールバック.

        簡易的な線形トレンド外挿 + 分散によるバンド推定。
        TimesFM の代替ではなく、接続確認・デモ用途。
        """
        if len(series) < 2:
            last = series[-1] if series else 0.0
            return {
                "point_forecast": [last] * horizon,
                "quantiles": {
                    "p10": [last * 0.9] * horizon,
                    "p50": [last] * horizon,
                    "p90": [last * 1.1] * horizon,
                },
                "horizon": horizon,
                "frequency": frequency,
                "model": "statistical-fallback (linear-trend)",
                "fallback_used": True,
                "context_length_used": len(series),
            }

        # 線形トレンド推定（最近8点を使用）
        n_ctx = min(len(series), 8)
        recent = series[-n_ctx:]
        n = len(recent)

        # 最小二乗法による傾き・切片
        x_mean = (n - 1) / 2
        y_mean = sum(recent) / n
        slope = sum((i - x_mean) * (v - y_mean) for i, v in enumerate(recent)) / max(
            sum((i - x_mean) ** 2 for i in range(n)), 1e-9
        )
        intercept = y_mean - slope * x_mean

        # 残差標準偏差
        preds_ctx = [intercept + slope * i for i in range(n)]
        residuals = [r - p for r, p in zip(recent, preds_ctx)]
        std = math.sqrt(sum(r ** 2 for r in residuals) / max(n - 1, 1))

        # 将来予測
        base_idx = n
        point_forecast = [intercept + slope * (base_idx + h) for h in range(horizon)]
        uncertainty = [std * math.sqrt(1 + (h + 1) / n) for h in range(horizon)]

        return {
            "point_forecast": [round(v, 4) for v in point_forecast],
            "quantiles": {
                "p10": [round(p - 1.28 * u, 4) for p, u in zip(point_forecast, uncertainty)],
                "p50": [round(p, 4) for p in point_forecast],
                "p90": [round(p + 1.28 * u, 4) for p, u in zip(point_forecast, uncertainty)],
            },
            "horizon": horizon,
            "frequency": frequency,
            "model": "statistical-fallback (linear-trend+residual-std)",
            "fallback_used": True,
            "context_length_used": len(series),
        }


# モジュールレベルのシングルトン
_bridge = TimesFMBridge()


def forecast(
    values: list[float],
    horizon: int = 8,
    frequency: str = "M",
    context_length: Optional[int] = None,
) -> dict:
    """時系列予測のモジュールレベルAPI.

    使い方:
        from AssetMgmt.dexter.tools.timesfm.bridge import forecast
        result = forecast([100, 105, 110, 108, 115], horizon=4, frequency="Q")
        print(result["point_forecast"])  # [118.2, 121.5, 124.1, 127.8]
        print(result["quantiles"]["p90"])  # 上側信頼区間
    """
    return _bridge.predict(values, horizon, frequency, context_length)


def is_available() -> bool:
    """TimesFM が利用可能かどうか."""
    return _bridge.is_available()
