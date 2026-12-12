"""Sample size / MDE / duration for a planned experiment (fixed horizon, or the sequential test of stats.py)."""
from math import ceil, sqrt

from pydantic import BaseModel, Field, model_validator

from .stats import MIN_UNITS, NORMAL, sequential_half_width, z_value


class PowerRequest(BaseModel):
    kind: str = Field(default='mean', pattern='^(mean|proportion)$')
    mean: float = Field(gt=0)                       # baseline mean, or conversion rate for proportions
    sd: float | None = Field(default=None, gt=0)    # per-unit standard deviation (mean metrics)
    mde: float = Field(gt=0, le=10)                 # relative minimum detectable effect, 0.05 = 5%
    alpha: float = Field(default=0.05, ge=0.001, le=0.2)
    power: float = Field(default=0.8, ge=0.5, le=0.99)
    weights: list[float] = Field(default_factory=lambda: [0.5, 0.5], min_length=2, max_length=10)
    control_index: int = Field(default=0, ge=0)
    primary_count: int = Field(default=1, ge=1, le=10)
    daily_units: float | None = Field(default=None, gt=0)
    correlation: float = Field(default=0.0, ge=0, lt=1)   # CUPED: correlation with the pre-period covariate
    sequential: bool = True

    @model_validator(mode='after')
    def valid(self):
        if self.kind == 'proportion' and self.mean >= 1:
            raise ValueError('转化率需要在 0 到 1 之间')
        if self.kind == 'mean' and self.sd is None:
            raise ValueError('请填写标准差')
        if self.control_index >= len(self.weights):
            raise ValueError('请选择对照组')
        if any(weight <= 0 for weight in self.weights):
            raise ValueError('流量权重必须大于 0')
        return self


def unit_variance(body: PowerRequest) -> float:
    variance = body.mean * (1 - body.mean) if body.kind == 'proportion' else body.sd ** 2
    return variance * (1 - body.correlation ** 2)


def calculate(body: PowerRequest) -> dict:
    total = sum(body.weights)
    weights = [value / total for value in body.weights]
    # Plan for the strictest Holm threshold or the sequential Bonferroni threshold.
    comparisons = (len(weights) - 1) * body.primary_count
    alpha = body.alpha / comparisons
    variance = unit_variance(body)
    spread = 1 / weights[body.control_index] + max(1 / w for i, w in enumerate(weights) if i != body.control_index)   # the smallest treatment arm decides
    effect = body.mde * body.mean
    z_sum = z_value(1 - alpha / 2) + z_value(body.power)
    fixed_units = z_sum ** 2 * variance * spread / effect ** 2
    units = fixed_units
    if body.sequential:
        def achieved(n):
            v = variance * spread / n
            half = sequential_half_width(v, alpha, n, n)
            return NORMAL.cdf((effect - half) / sqrt(v)) + NORMAL.cdf((-effect - half) / sqrt(v))
        low, high = fixed_units, fixed_units * 2
        while achieved(high) < body.power and high < fixed_units * 64:
            high *= 2
        for _ in range(60):
            middle = (low + high) / 2
            low, high = (middle, high) if achieved(middle) < body.power else (low, middle)
        units = high
    inflation = units / fixed_units
    # Round arm requirements first so the plan matches the displayed allocation.
    minimum = MIN_UNITS / min(weights)
    def allocation(required):
        return [ceil(max(minimum, required) * weight) for weight in weights]
    per_variant = allocation(units)
    fixed = sum(allocation(fixed_units))
    unadjusted = sum(allocation(units / (1 - body.correlation ** 2)))
    units = sum(per_variant)
    days = ceil(units / body.daily_units) if body.daily_units else None
    curve = []
    if body.daily_units:
        for span in (7, 14, 21, 28, 42, 56):
            if span * body.daily_units < minimum:
                continue
            n = span * body.daily_units / inflation
            curve.append({'days': span, 'units': ceil(span * body.daily_units), 'mde': z_sum * sqrt(variance * spread / n) / body.mean})
    return {'total_units': units, 'per_variant': per_variant, 'days': days,
            'days_without_cuped': ceil(unadjusted / body.daily_units) if body.daily_units else None,
            'fixed_units': fixed, 'inflation': units / fixed, 'alpha_per_comparison': alpha, 'mde_curve': curve}
