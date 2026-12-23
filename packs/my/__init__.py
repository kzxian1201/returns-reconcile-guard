"""Malaysia pack. Importing it registers the pack currency (MYR, 2 decimals)."""

from core.money import register_currency

register_currency("MYR", 2)
