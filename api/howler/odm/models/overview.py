# mypy: ignore-errors

from howler import odm


@odm.model(index=True, store=True, description="Model of overviews")
class Overview(odm.Model):
    overview_id: str = odm.UUID(description="A UUID for this overview")
    analytic: str = odm.CaseInsensitiveKeyword(description="The analytic which this overview applies to.")
    detection: str | None = odm.CaseInsensitiveKeyword(
        description="The detection which this overview applies to.", optional=True
    )
    owner: str | None = odm.Keyword(
        description="The person to whom this overview belongs.",
        optional=True,
    )
    content: str = odm.Text(description="The markdown to show when this overview is used.")
