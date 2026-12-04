"""Localized label model."""

from __future__ import annotations

from howler.models import HowlerBaseModel, Text, register_model


@register_model(
    index=True,
    store=True,
    description="The dossier object stores individual tabs/fields for a given alert.",
    embedded=True,
)
class LocalizedLabel(HowlerBaseModel):
    """A label localized to English and French."""

    en: Text
    """The english localization of a label"""
    fr: Text
    """The french localization of a label"""
