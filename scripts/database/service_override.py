"""Client options for a pinned migration endpoint."""
from recovery import Service


class ServiceOverride:
    """The same pinned endpoint with extra client environment: another login
    with a temporary password file, or a fixed message locale."""

    def __init__(self, service: Service, **overrides: str):
        self.service, self.overrides = service, overrides
        self.name, self.values = service.name, service.values

    def env(self, *, database: str | None = None, readonly: bool = True) -> dict[str, str]:
        env = self.service.env(database=database, readonly=readonly)
        env.update(self.overrides)
        return env

    def connection(self, database: str | None = None) -> str:
        return self.service.connection(database)
