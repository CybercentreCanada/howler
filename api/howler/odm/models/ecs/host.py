from howler import odm


@odm.model(
    index=True,
    store=True,
    description=("A host is defined as a general computing instance."),
)
class Host(odm.Model):
    id: str | None = odm.Optional(odm.Keyword(description="Unique host id. Use Agent ID for HBS."))
    ip: list[str] = odm.List(odm.IP(), default=[], description="Host ip addresses.")
    mac: list[str] = odm.List(odm.Keyword(), default=[], description="Host MAC addresses.")
    name: str | None = odm.Optional(odm.Keyword(description="Name of the host."))
    hostname: str | None = odm.Optional(
        odm.Keyword(
            description="Hostname of the host. It normally contains what the hostname "
            "command returns on the host machine"
        )
    )
    domain: str | None = odm.Optional(odm.Keyword(description="Domain the host is a member of."))
    type: str | None = odm.Optional(odm.Keyword(description="As described by CSP."))
